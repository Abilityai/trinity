"""
Database schema definitions for Trinity platform.

Contains all CREATE TABLE and CREATE INDEX statements.
Schema creation is idempotent via IF NOT EXISTS.

Tables are organized by feature area:
- Core: users, agent_ownership, agent_sharing
- Auth: mcp_api_keys, email_whitelist, email_login_codes
- Schedules: agent_schedules, schedule_executions
- Chat: chat_sessions, chat_messages
- Activities: agent_activities
- Permissions: agent_permissions
- Shared Folders: agent_shared_folder_config
- Shared Files (outbound): agent_shared_files
- Settings: system_settings
- Public Links: agent_public_links, public_link_verifications, public_link_usage
- Public Chat: public_chat_sessions, public_chat_messages, public_user_memory, public_user_memory_writes
- Tandem: agent_role_readiness, seat_decisions, seat_ask_class_state
- Git: agent_git_config
- Skills: agent_skills
- Tags: agent_tags
- System Views: system_views
- Subscriptions: subscription_credentials
- Dashboard History: agent_dashboard_values
"""

# =============================================================================
# Table Definitions
# =============================================================================

TABLES = {
    # -------------------------------------------------------------------------
    # Core Tables
    # -------------------------------------------------------------------------
    "users": """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT,
            role TEXT NOT NULL DEFAULT 'user',
            auth0_sub TEXT UNIQUE,
            name TEXT,
            picture TEXT,
            email TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            last_login TEXT,
            suspended_at TEXT,
            github_pat_encrypted TEXT
        )
    """,

    # SUB-001: Subscription credentials. Declared before agent_ownership so the
    # subscription_id foreign key target exists if FKs are ever turned on.
    "subscription_credentials": """
        CREATE TABLE IF NOT EXISTS subscription_credentials (
            id TEXT PRIMARY KEY,
            name TEXT UNIQUE NOT NULL,
            encrypted_credentials TEXT NOT NULL,
            subscription_type TEXT,
            rate_limit_tier TEXT,
            owner_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (owner_id) REFERENCES users(id)
        )
    """,

    "agent_ownership": """
        CREATE TABLE IF NOT EXISTS agent_ownership (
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
            max_parallel_tasks INTEGER DEFAULT 3,
            execution_timeout_seconds INTEGER DEFAULT 3600,
            avatar_identity_prompt TEXT,
            avatar_updated_at TEXT,
            is_default_avatar INTEGER DEFAULT 0,
            require_email INTEGER DEFAULT 0,
            open_access INTEGER DEFAULT 0,
            max_backlog_depth INTEGER DEFAULT 50,
            group_auth_mode TEXT DEFAULT 'none',
            voice_system_prompt TEXT,
            voice_name TEXT,
            public_channel_model TEXT,
            default_model TEXT,
            runtime TEXT,
            runtime_model TEXT,
            public_channel_system_prompt TEXT,
            guardrails_config TEXT,
            file_sharing_enabled INTEGER DEFAULT 0,
            circuit_breaker_enabled INTEGER DEFAULT 0,
            mcp_exposed INTEGER DEFAULT 0,
            a2a_exposed INTEGER DEFAULT 0,
            a2a_scope TEXT DEFAULT 'public',  -- inert since ent#885; drop under #746
            a2a_keyless_internal INTEGER DEFAULT 1,  -- inert since ent#885; drop under #746
            operator_resume_enabled INTEGER,  -- tri-state since ent#1108: NULL = platform default (on), 0 = owner OFF, 1 = owner ON
            wake_on_ending INTEGER,
            memory_opt_out INTEGER DEFAULT 0,
            tts_voice_replies_enabled INTEGER DEFAULT 0,
            tts_voice_id TEXT,
            tts_voice_telegram_enabled INTEGER DEFAULT 1,
            tts_voice_slack_enabled INTEGER DEFAULT 1,
            tts_voice_whatsapp_enabled INTEGER DEFAULT 1,
            deleted_at TEXT,
            is_ephemeral INTEGER DEFAULT 0,
            ephemeral_max_executions INTEGER,
            ephemeral_expires_at TEXT,
            spawned_by_agent TEXT,
            spawned_by_key_id TEXT,
            volume_base_name TEXT,
            display_label TEXT,
            opencode_provider TEXT,
            FOREIGN KEY (owner_id) REFERENCES users(id),
            FOREIGN KEY (subscription_id) REFERENCES subscription_credentials(id)
        )
    """,

    "agent_sharing": """
        CREATE TABLE IF NOT EXISTS agent_sharing (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_name TEXT NOT NULL,
            shared_with_email TEXT NOT NULL,
            shared_by_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            allow_proactive INTEGER DEFAULT 0,
            FOREIGN KEY (shared_by_id) REFERENCES users(id),
            UNIQUE(agent_name, shared_with_email)
        )
    """,

    # -------------------------------------------------------------------------
    # Auth Tables
    # -------------------------------------------------------------------------
    "mcp_api_keys": """
        CREATE TABLE IF NOT EXISTS mcp_api_keys (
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
            agent_name TEXT,
            scope TEXT DEFAULT 'user',
            FOREIGN KEY (user_id) REFERENCES users(id)
        )
    """,

    # Per-agent MCP connector config (ent#46; OSS-core since #118). Kept the
    # `enterprise_connectors` name so existing enterprise installs adopt their data
    # with zero migration. The scoped key lives in mcp_api_keys (scope='connector').
    "enterprise_connectors": """
        CREATE TABLE IF NOT EXISTS enterprise_connectors (
            agent_name TEXT PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 0,
            exposed_playbooks TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """,

    "email_whitelist": """
        CREATE TABLE IF NOT EXISTS email_whitelist (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            added_by TEXT NOT NULL,
            added_at TEXT NOT NULL,
            source TEXT NOT NULL,
            default_role TEXT NOT NULL DEFAULT 'user',
            FOREIGN KEY (added_by) REFERENCES users(id)
        )
    """,

    "email_login_codes": """
        CREATE TABLE IF NOT EXISTS email_login_codes (
            id TEXT PRIMARY KEY,
            email TEXT NOT NULL,
            code TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            verified INTEGER DEFAULT 0,
            used_at TEXT,
            purpose TEXT
        )
    """,

    # -------------------------------------------------------------------------
    # Schedule Tables
    # -------------------------------------------------------------------------
    "agent_schedules": """
        CREATE TABLE IF NOT EXISTS agent_schedules (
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
            -- #913: NULL ⇒ inherit from agent_ownership.execution_timeout_seconds.
            -- Dropped the DEFAULT 3600 that masked per-agent timeout for cron.
            timeout_seconds INTEGER,
            allowed_tools TEXT,
            model TEXT,
            max_retries INTEGER DEFAULT 0,
            retry_delay_seconds INTEGER DEFAULT 60,
            validation_enabled INTEGER DEFAULT 0,
            validation_prompt TEXT,
            validation_timeout_seconds INTEGER DEFAULT 120,
            webhook_token TEXT,
            webhook_enabled INTEGER DEFAULT 0,
            -- trinity-enterprise#77: optional HMAC signature auth on the public
            -- webhook. webhook_secret_encrypted is an AES-256-GCM envelope
            -- (Invariant #12); webhook_auth_enabled gates verification. Both
            -- default off — a plain token-in-URL webhook is unchanged.
            webhook_secret_encrypted TEXT,
            webhook_auth_enabled INTEGER DEFAULT 0,
            -- ent#498: deliver this schedule's output into one person's
            -- Workspace conversation with the agent. NULL — every existing row,
            -- no backfill — is today's behaviour: the run terminates in an
            -- execution row and nothing is delivered. The resolver fails CLOSED
            -- on NULL, and an address that can no longer reach the agent is a
            -- refused dispatch rather than a silent drop.
            deliver_to_workspace_email TEXT,
            -- ent#1391: mail each run's result to the person who turned it on.
            -- Their id, never an address: the address is read from their account
            -- at each send. NULL — every existing row — mails nothing. The error
            -- pair says why the last result mail did not go (NULL after one that did).
            email_results_user_id INTEGER,
            email_results_error TEXT,
            email_results_error_at TEXT,
            deleted_at TEXT,
            FOREIGN KEY (owner_id) REFERENCES users(id)
        )
    """,

    "schedule_executions": """
        CREATE TABLE IF NOT EXISTS schedule_executions (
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
            context_used INTEGER,
            context_max INTEGER,
            cost REAL,
            tool_calls TEXT,
            execution_log TEXT,
            model_used TEXT,
            subscription_id TEXT,
            attempt_number INTEGER DEFAULT 1,
            retry_of_execution_id TEXT,
            retry_scheduled_at TEXT,
            business_status TEXT,
            validated_at TEXT,
            validation_execution_id TEXT,
            validates_execution_id TEXT,
            compact_metadata TEXT,
            turn_integrity TEXT,
            source_user_id INTEGER,
            source_user_email TEXT,
            source_agent_name TEXT,
            source_mcp_key_id TEXT,
            source_mcp_key_name TEXT,
            claude_session_id TEXT,
            queued_at TEXT,
            backlog_metadata TEXT,
            fan_out_id TEXT,
            fan_out_task_id TEXT,
            retry_count INTEGER DEFAULT 0,
            loop_id TEXT,
            claim_token TEXT,
            lease_expires_at TEXT,
            claimed_by_worker TEXT,
            redelivery_count INTEGER DEFAULT 0,
            source_channel TEXT,
            source_channel_chat_id TEXT,
            source_channel_thread TEXT,
            source_channel_agent TEXT,
            source_channel_client TEXT,
            source_host TEXT,
            -- ent#555: which canvas the user had OPEN when they sent this turn.
            -- Context, never authority — it says what is being discussed and
            -- never widens what the agent may read or write. Validated against
            -- the agent's own canvases at the boundary that stamps it.
            open_canvas_id TEXT,
            -- #2806: agent-to-agent hops from a non-agent root. NULL = root (0).
            chain_depth INTEGER,
            -- #2843: the conversation this turn continues; at most one running
            -- row per (agent, key). NULL = no conversation guard.
            conversation_key TEXT,
            -- ent#862: AAuth peer identity that triggered this execution,
            -- e.g. aauth:agent@peer.example.com. NULL for non-AAuth callers.
            a2a_caller_identity TEXT,
            -- #3380: the /chat thread this turn answers, so a watchdog-claimed
            -- result can still write its reply there. NULL = not a /chat turn.
            chat_session_id TEXT,
            -- ent#1225: the turn this row continues, written by the platform
            -- only for a turn RUNNING on that agent when it was recorded. A
            -- continuation trigger (caller_wake, operator_response,
            -- operator_ending, skill_gate) is rated as that turn; a delegated
            -- callee row records the caller's turn. NULL = none.
            continues_execution_id TEXT,
            -- #1512: the record of a script playbook run (JSON object:
            -- playbook, script, exit code, commit, ...). NULL = a model run.
            script_run TEXT,
            -- abilityai/trinity-enterprise#1625: the account a channel DM, a public-link
            -- session or a keyless MCP caller verified and matched at
            -- dispatch, written only by those doors. The row is rated as that
            -- account; NULL = no match (a visitor, as before).
            source_matched_user_id INTEGER,
            -- trinity-enterprise#1987: what the run-context admitter noted about
            -- the agent call that started this row, opaque to the platform.
            -- NULL = nothing noted (always, with no admitter registered).
            run_context TEXT,
            FOREIGN KEY (schedule_id) REFERENCES agent_schedules(id)
        )
    """,

    # -------------------------------------------------------------------------
    # Agent Loops (#740) — sequential bounded task execution
    # -------------------------------------------------------------------------
    "agent_loops": """
        CREATE TABLE IF NOT EXISTS agent_loops (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            message_template TEXT NOT NULL,
            max_runs INTEGER NOT NULL,
            stop_signal TEXT,
            delay_seconds INTEGER NOT NULL DEFAULT 0,
            timeout_per_run INTEGER,
            max_duration_seconds INTEGER,
            max_cost_usd REAL,
            no_progress_threshold INTEGER,
            on_failure TEXT NOT NULL DEFAULT 'abort',
            max_consecutive_failures INTEGER NOT NULL DEFAULT 3,
            model TEXT,
            allowed_tools TEXT,
            status TEXT NOT NULL,
            runs_completed INTEGER NOT NULL DEFAULT 0,
            failed_runs INTEGER NOT NULL DEFAULT 0,
            stop_reason TEXT,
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
            next_run_at TEXT,
            stop_requested_at TEXT,
            chain_depth INTEGER,
            run_context TEXT
        )
    """,

    "agent_loop_runs": """
        CREATE TABLE IF NOT EXISTS agent_loop_runs (
            id TEXT PRIMARY KEY,
            loop_id TEXT NOT NULL,
            run_number INTEGER NOT NULL,
            execution_id TEXT,
            status TEXT NOT NULL,
            response TEXT,
            error TEXT,
            cost REAL,
            duration_ms INTEGER,
            started_at TEXT NOT NULL,
            completed_at TEXT,
            FOREIGN KEY (loop_id) REFERENCES agent_loops(id)
        )
    """,

    # Agent self-reminders (#1296) — durable one-shot deferred self-trigger.
    # The standalone scheduler arms a DateTrigger per pending row and, on fire,
    # dispatches a normal execution of the same agent (triggered_by="reminder").
    "agent_reminders": """
        CREATE TABLE IF NOT EXISTS agent_reminders (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            message TEXT NOT NULL,
            fire_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            model TEXT,
            timeout_seconds INTEGER,
            allowed_tools TEXT,
            owner_id INTEGER,
            created_by_email TEXT,
            source_agent_name TEXT,
            source_mcp_key_id TEXT,
            execution_id TEXT,
            fire_attempts INTEGER NOT NULL DEFAULT 0,
            firing_at TEXT,
            error TEXT,
            created_at TEXT NOT NULL,
            fired_at TEXT,
            cancelled_at TEXT
        )
    """,

    # -------------------------------------------------------------------------
    # Chat Tables
    # -------------------------------------------------------------------------
    "chat_sessions": """
        CREATE TABLE IF NOT EXISTS chat_sessions (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            user_email TEXT NOT NULL,
            started_at TEXT NOT NULL,
            last_message_at TEXT NOT NULL,
            message_count INTEGER DEFAULT 0,
            total_cost REAL DEFAULT 0.0,
            total_context_used INTEGER DEFAULT 0,
            total_context_max INTEGER DEFAULT 200000,
            status TEXT DEFAULT 'active',
            subscription_id TEXT,
            cached_claude_session_id TEXT,
            FOREIGN KEY (user_id) REFERENCES users(id)
        )
    """,

    "chat_messages": """
        CREATE TABLE IF NOT EXISTS chat_messages (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            agent_name TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            user_email TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            cost REAL,
            context_used INTEGER,
            context_max INTEGER,
            tool_calls TEXT,
            execution_time_ms INTEGER,
            source TEXT DEFAULT 'text',
            subscription_id TEXT,
            output_tokens INTEGER,
            FOREIGN KEY (session_id) REFERENCES chat_sessions(id),
            FOREIGN KEY (user_id) REFERENCES users(id)
        )
    """,

    # -------------------------------------------------------------------------
    # Session Tables (Session tab — --resume-default chat surface)
    #
    # Parallel to chat_sessions / chat_messages but with cached_claude_session_id
    # to drive per-session ``claude --resume`` and per-message tracking of
    # cache_read_tokens + the actual Claude UUID a turn ran under. See
    # docs/planning/SESSION_TAB_2026-04.md.
    # -------------------------------------------------------------------------
    "agent_sessions": """
        CREATE TABLE IF NOT EXISTS agent_sessions (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            user_email TEXT NOT NULL,
            started_at TEXT NOT NULL,
            last_message_at TEXT NOT NULL,
            message_count INTEGER DEFAULT 0,
            total_cost REAL DEFAULT 0.0,
            total_context_used INTEGER DEFAULT 0,
            total_context_max INTEGER DEFAULT 200000,
            status TEXT DEFAULT 'active',
            subscription_id TEXT,
            cached_claude_session_id TEXT,
            last_resume_at TEXT,
            consecutive_resume_failures INTEGER DEFAULT 0,
            compact_count INTEGER DEFAULT 0,
            FOREIGN KEY (user_id) REFERENCES users(id)
        )
    """,

    "agent_session_messages": """
        CREATE TABLE IF NOT EXISTS agent_session_messages (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            agent_name TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            user_email TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            cost REAL,
            context_used INTEGER,
            context_max INTEGER,
            cache_read_tokens INTEGER,
            tool_calls TEXT,
            execution_time_ms INTEGER,
            claude_session_id TEXT,
            compact_metadata TEXT,
            FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE CASCADE,
            FOREIGN KEY (user_id) REFERENCES users(id)
        )
    """,

    # -------------------------------------------------------------------------
    # Activity Tables
    # -------------------------------------------------------------------------
    "agent_activities": """
        CREATE TABLE IF NOT EXISTS agent_activities (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            activity_type TEXT NOT NULL,
            activity_state TEXT NOT NULL,  -- started, completed, failed, cancelled (#1332)
            parent_activity_id TEXT,
            started_at TEXT NOT NULL,
            completed_at TEXT,
            duration_ms INTEGER,
            user_id INTEGER,
            triggered_by TEXT NOT NULL,
            related_chat_message_id TEXT,
            related_execution_id TEXT,
            details TEXT,
            error TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id),
            FOREIGN KEY (parent_activity_id) REFERENCES agent_activities(id),
            FOREIGN KEY (related_chat_message_id) REFERENCES chat_messages(id),
            FOREIGN KEY (related_execution_id) REFERENCES schedule_executions(id)
        )
    """,

    # -------------------------------------------------------------------------
    # Agent Reports (#918) — agent-published structured telemetry/domain reports
    # -------------------------------------------------------------------------
    # ent#438 — the agent canvas. One ROW per (agent, canvas_id), so "update it
    # over time" is an upsert and the surface is addressable by construction.
    # Deliberately not modelled on `agent_reports`: a report is an immutable
    # thing published once and accumulated; a canvas is one living surface the
    # agent keeps current. No retention window — the table is bounded by that
    # composite key rather than growing per publish.
    "agent_canvases": """
        CREATE TABLE IF NOT EXISTS agent_canvases (
            agent_name TEXT NOT NULL,
            canvas_id TEXT NOT NULL,
            title TEXT,
            -- Ordered JSON array of {kind, title?, payload} blocks. Agent-
            -- authored and free-form INSIDE a block's payload, which is why
            -- `audience` below is a sibling column and never a key in here
            -- (the ent#364 rule).
            blocks TEXT NOT NULL,
            -- 'operator' (default) | 'roster'. An explicit agent act is what
            -- puts a canvas in front of a client; the default is fail-closed.
            audience TEXT NOT NULL DEFAULT 'operator',
            schema_version INTEGER DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            -- Which execution last wrote it. Provenance, and the thing that
            -- makes the derived staleness claim checkable rather than a guess.
            updated_by_execution_id TEXT,
            -- ent#537: starter layout by name ('dashboard' | 'report' |
            -- 'brief' | 'status-board'); NULL = stacked blocks. A property of
            -- the surface, like `audience`; a block's `slot` lives in `blocks`.
            template TEXT,
            -- ent#553: pinned canvases sort above the rest so the default one
            -- and the ones in daily use stay reachable as the pile grows. A
            -- HUMAN's ordering preference, not the agent's — the write path
            -- never sets it, so an agent cannot pin itself to the top.
            pinned INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (agent_name, canvas_id)
        )
    """,

    # ent#413 — per-user UI preferences (OSS-core by explicit decision). A
    # generic (user_id, key) → JSON-object record, NOT a grid-only table: the
    # Dashboard Grid's three blobs (`grid_layout` / `grid_widgets` / `grid_org`)
    # are the first keys, and the next per-user UI state (view mode, list
    # filters) is a new allowlisted key in services/user_preferences_service.py,
    # never a new table. `updated_at` is per KEY on purpose — it is the
    # compare-and-set base the PUT contract needs, which one JSON column on
    # `users` could not express. Values are size-capped at the service (413).
    "user_ui_preferences": """
        CREATE TABLE IF NOT EXISTS user_ui_preferences (
            user_id INTEGER NOT NULL,
            key TEXT NOT NULL,
            value_json TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (user_id, key),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """,

    "agent_reports": """
        CREATE TABLE IF NOT EXISTS agent_reports (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            user_id INTEGER,
            report_type TEXT NOT NULL,
            title TEXT NOT NULL,
            payload TEXT NOT NULL,
            display_hint TEXT,
            schema_version INTEGER DEFAULT 1,
            period_start TEXT,
            period_end TEXT,
            created_at TEXT NOT NULL,
            -- ent#365: who this report is FOR. NULL = operator-only, which is
            -- what every report published before this column meant. A validated
            -- column rather than a key inside `payload`, for the ent#364 reason:
            -- `payload` is agent-authored free-form JSON, so an audience buried
            -- there would let the agent decide whose Workspace it appears in.
            addressed_to_email TEXT,
            -- The Workspace chat the report was produced in, resolved
            -- SERVER-side from the publishing turn — never accepted from the
            -- agent. NULL = not tied to a chat (a scheduled run), which still
            -- lists on the agent page.
            portal_session_id TEXT,
            FOREIGN KEY (user_id) REFERENCES users(id)
        )
    """,

    # -------------------------------------------------------------------------
    # Workspace / client portal (epic #78; moved from the entitled enterprise
    # seam to OSS core by ent#356).
    #
    # The `enterprise_` prefix is HISTORICAL and deliberately kept: these tables
    # already exist on every entitled install, created by the enterprise runner,
    # and renaming them would force a data migration the move explicitly
    # forbids. Every statement is IF NOT EXISTS, so adopting them onto the OSS
    # track is a no-op there and a plain create on a fresh/community build.
    #
    # A portal client is a VERIFIED EMAIL, not a `users` row, and does not go
    # through the public-link surface — so neither `chat_messages` (user_id
    # scoped) nor `public_chat_messages` (link_id scoped) fits; hence a small
    # dedicated pair keyed by (agent, client email).
    # -------------------------------------------------------------------------
    # ent#358: the last three columns make a Workspace thread RESUMABLE — the
    # same trio `agent_sessions` carries. A thread now reattaches to its Claude
    # session (`claude --print --resume <uuid>`) instead of replaying history as
    # a prompt prefix, which is what let the Workspace absorb the Session
    # surface without downgrading continuity.
    "enterprise_portal_sessions": """
        CREATE TABLE IF NOT EXISTS enterprise_portal_sessions (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            client_email TEXT NOT NULL,
            title TEXT,
            created_at TEXT NOT NULL,
            last_message_at TEXT,
            message_count INTEGER NOT NULL DEFAULT 0,
            cached_claude_session_id TEXT,
            last_resume_at TEXT,
            consecutive_resume_failures INTEGER NOT NULL DEFAULT 0,
            -- ent#473: which hand wrote `title`. NULL = the derived fallback
            -- (or a pre-#473 row), 'generated' = the ent#186 model title,
            -- 'user' = a person renamed it — and a person's title is never
            -- overwritten by generation.
            title_source TEXT,
            -- ent#523: the pinned Main chat. Exactly one LIVE row per
            -- (agent_name, client_email) carries is_main = 1 — enforced by the
            -- partial unique index below, which is also what makes
            -- `ensure_main_session` safe to race. Main is the place the agent
            -- reaches you: an agent-initiated message, an ask raised outside a
            -- chat (ent#364/#429) and a scheduled brief (ent#498) land here
            -- unless the row names another session.
            is_main INTEGER NOT NULL DEFAULT 0,
            -- ent#523: set by Reset, which retires the current Main and mints a
            -- fresh one. An archived row is an ordinary past chat — still
            -- readable, still resumable, still renameable — it has simply
            -- stopped being the one the agent reaches you in. NULL = live.
            archived_at TEXT
        )
    """,

    "enterprise_portal_messages": """
        CREATE TABLE IF NOT EXISTS enterprise_portal_messages (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            client_email TEXT NOT NULL,
            session_id TEXT,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            cost REAL,
            created_at TEXT NOT NULL,
            -- ent#534: NULL for a typed turn; 'voice' for a turn spoken in a
            -- Workspace voice call. `voice_call_id` groups one call's rows so
            -- the chat can fold them into one "Voice call · N min" block no
            -- matter how many rows the history window returns or what typed
            -- rows landed between them.
            source TEXT,
            voice_call_id TEXT,
            -- #3265: what a user turn carried, as a JSON list of
            -- {filename, size_bytes, mime_type} (or {filename, failed, error}
            -- for an upload that did not land). NULL for every other row.
            attachments TEXT,
            -- #3166: the execution (turn) that wrote the row. NULL on rows from
            -- before the column and on rows no turn wrote (completion reports).
            execution_id TEXT,
            -- trinity#3402: as `public_chat_messages.gate_hold` — a turn the
            -- gate held or refused, and its notice, never replayed to the agent.
            gate_hold TEXT
        )
    """,

    # ent#359 — per-user chat state for the Workspace sidebar: which chats the
    # user starred, and how far they have read.
    #
    # A separate table rather than columns on the chat row, for two reasons. A
    # room (`shared_sessions`) is shared between several users, so a star stored
    # on the room row would be one user's star imposed on everyone in it. And
    # rooms live in the enterprise submodule, so a per-kind column would put half
    # of one feature in each repo. Keyed by the caller's own email, so the row IS
    # the per-user scope — there is nothing to filter on read.
    "enterprise_portal_chat_state": """
        CREATE TABLE IF NOT EXISTS enterprise_portal_chat_state (
            client_email TEXT NOT NULL,
            chat_kind TEXT NOT NULL,
            chat_id TEXT NOT NULL,
            starred_at TEXT,
            last_read_at TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (client_email, chat_kind, chat_id)
        )
    """,

    "enterprise_client_blocks": """
        CREATE TABLE IF NOT EXISTS enterprise_client_blocks (
            email TEXT PRIMARY KEY,
            blocked_at TEXT NOT NULL,
            blocked_by_id TEXT,
            blocked_by_email TEXT,
            reason TEXT
        )
    """,

    # -------------------------------------------------------------------------
    # Multi-agent rooms — OSS core (ent#169, moved out of the entitled seam by
    # ent#443). "A room is a shared persistent RECORD, never a shared CONTEXT":
    # each agent keeps its own isolated session and is handed only the
    # transcript it has not seen (`last_read_seq`), so a room does not cost N x
    # tokens and turn-taking stays mechanical — you are woken iff @mentioned.
    #
    # The `enterprise_` prefix is retained history, exactly as for the portal
    # tables above: every entitled install already holds live transcripts under
    # these names, and renaming them would be the data migration the move
    # forbids. It is provenance, not a licensing claim — see
    # `shared_sessions/__init__.py`.
    # -------------------------------------------------------------------------
    "enterprise_rooms": """
        CREATE TABLE IF NOT EXISTS enterprise_rooms (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            topic TEXT,
            created_by TEXT,
            status TEXT NOT NULL DEFAULT 'open',      -- open | closed
            stop_reason TEXT,                          -- user_closed|max_messages|max_cost|expired
            -- The effective default is `service.DEFAULT_MAX_MESSAGES` (200
            -- since #2620); every insert supplies this column explicitly, so
            -- this DDL value only ever applies to a row written around the
            -- accessor. Left at 60 because the applied Alembic revision
            -- (0044) carries the same literal and rewriting an applied
            -- migration is worse than a fallback nobody reaches.
            max_messages INTEGER NOT NULL DEFAULT 60,
            max_cost_usd REAL,                         -- NULL = uncapped
            expires_at TEXT,                           -- ISO-Z; NULL = no TTL
            created_at TEXT NOT NULL,
            closed_at TEXT
        )
    """,

    "enterprise_room_participants": """
        CREATE TABLE IF NOT EXISTS enterprise_room_participants (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            room_id TEXT NOT NULL,
            kind TEXT NOT NULL,                        -- agent | user | workspace_user
            identity TEXT NOT NULL,                    -- agent name, user id, or verified email
            role TEXT NOT NULL DEFAULT 'member',       -- member | scribe | moderator | collaborator
            joined_at TEXT NOT NULL,
            left_at TEXT,
            -- THE delta-injection cursor: the highest seq this participant has seen.
            last_read_seq INTEGER NOT NULL DEFAULT 0,
            -- Per-(agent, room) Claude session for --resume continuity, plus the
            -- Session-tab cold-fallback counter.
            cached_session_id TEXT,
            consecutive_resume_failures INTEGER NOT NULL DEFAULT 0,
            -- trinity-enterprise#701: the first seq a PERSON may read. 0 = the
            -- whole transcript (the creator, every row before #701); a person
            -- seated mid-conversation starts at the seq after the last message.
            visible_from_seq INTEGER NOT NULL DEFAULT 0,
            UNIQUE(room_id, kind, identity)
        )
    """,

    "enterprise_room_messages": """
        CREATE TABLE IF NOT EXISTS enterprise_room_messages (
            id TEXT PRIMARY KEY,
            room_id TEXT NOT NULL,
            seq INTEGER NOT NULL,                      -- monotonic per room
            sender_kind TEXT NOT NULL,                 -- agent | user | workspace_user | system
            sender_identity TEXT,
            kind TEXT NOT NULL DEFAULT 'message',      -- what the row is: message | system | chain_paused | chain_continued (#4302); sender_kind says who
            mentions TEXT,                             -- JSON array of agent names
            content TEXT NOT NULL,
            execution_id TEXT,                         -- schedule_executions.id (nullable)
            created_at TEXT NOT NULL,
            UNIQUE(room_id, seq)
        )
    """,

    # trinity#3402 — the room messages one agent's skill gate stopped: a post
    # it held (or refused for good) and the notice line, per agent. Every wake
    # of that agent leaves them out of what it is shown and of what the gate
    # scans; other agents still read them. `gate_hold` is the request id or
    # `refused:<code>`. No `enterprise_` prefix: on the room tables that prefix
    # is the three legacy names' history.
    "room_gate_holds": """
        CREATE TABLE IF NOT EXISTS room_gate_holds (
            room_id TEXT NOT NULL,
            agent_name TEXT NOT NULL,
            seq INTEGER NOT NULL,
            gate_hold TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (room_id, agent_name, seq)
        )
    """,

    # -------------------------------------------------------------------------
    # Local product-event capture — activation funnel, Tier-1 (ent#184)
    # Local-only, default-on, zero egress. Wizard step transitions are emitted;
    # first-value events are derived on read from audit_log/agent_activities.
    # -------------------------------------------------------------------------
    "product_events": """
        CREATE TABLE IF NOT EXISTS product_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            installation_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            event_context TEXT,
            created_at TEXT NOT NULL
        )
    """,

    # Behavioral evaluations (ent#206) — the referee surface.
    # A run's quality score, written ONLY by the platform/evaluator, never by the
    # graded agent's key (the load-bearing rule of the eval epic). `completion`
    # mirrors schedule_executions clean-exit; `quality` is the separate axis.
    # -------------------------------------------------------------------------
    "agent_evaluations": """
        CREATE TABLE IF NOT EXISTS agent_evaluations (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            execution_id TEXT,
            archetype TEXT,
            completion INTEGER,
            quality REAL,
            checks_json TEXT,
            judge_json TEXT,
            evaluator TEXT NOT NULL,
            created_at TEXT NOT NULL,
            -- ent#366: what was rated, when the evaluation is a one-click
            -- workspace rating rather than a graded run. NULL on every row
            -- written before this — a Tier-0 pass grades an execution, not an
            -- object someone clicked.
            target_kind TEXT,
            target_id TEXT,
            -- The optional free text on a negative rating. Client-authored and
            -- therefore untrusted: the read path strips it for an agent
            -- principal (ent#366 — tallies are a signal, a stranger's verbatim
            -- words in the rated agent's context are an injection surface).
            comment TEXT,
            updated_at TEXT,
            FOREIGN KEY (execution_id) REFERENCES schedule_executions(id)
        )
    """,

    # -------------------------------------------------------------------------
    # Notifications (NOTIF-001)
    # -------------------------------------------------------------------------
    "agent_notifications": """
        CREATE TABLE IF NOT EXISTS agent_notifications (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            notification_type TEXT NOT NULL,
            title TEXT NOT NULL,
            message TEXT,
            priority TEXT DEFAULT 'normal',
            category TEXT,
            metadata TEXT,
            status TEXT DEFAULT 'pending',
            created_at TEXT NOT NULL,
            acknowledged_at TEXT,
            acknowledged_by TEXT
        )
    """,

    # -------------------------------------------------------------------------
    # Permission Tables
    # -------------------------------------------------------------------------
    "agent_permissions": """
        CREATE TABLE IF NOT EXISTS agent_permissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_agent TEXT NOT NULL,
            target_agent TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            created_by TEXT NOT NULL,
            UNIQUE(source_agent, target_agent)
        )
    """,

    # -------------------------------------------------------------------------
    # Shared Folder Tables
    # -------------------------------------------------------------------------
    "agent_shared_folder_config": """
        CREATE TABLE IF NOT EXISTS agent_shared_folder_config (
            agent_name TEXT PRIMARY KEY,
            expose_enabled INTEGER DEFAULT 0,
            consume_enabled INTEGER DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """,

    # -------------------------------------------------------------------------
    # Shared Files (outbound agent-to-user file sharing via public URL)
    # -------------------------------------------------------------------------
    "agent_shared_files": """
        CREATE TABLE IF NOT EXISTS agent_shared_files (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            filename TEXT NOT NULL,
            stored_filename TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            mime_type TEXT,
            download_token TEXT UNIQUE NOT NULL,
            created_by TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            revoked_at TEXT,
            one_time INTEGER DEFAULT 0,
            consumed_at TEXT,
            download_count INTEGER DEFAULT 0,
            last_downloaded_at TEXT,
            addressed_to_email TEXT,
            addressed_to_channel TEXT,
            audience_source TEXT,
            FOREIGN KEY (agent_name) REFERENCES agent_ownership(agent_name)
                ON DELETE CASCADE ON UPDATE CASCADE
        )
    """,

    # #2582 / ent#548 — per-viewer dismissal of an agent-shared file.
    #
    # A file has ONE addressee (ent#549), so "remove it from MY list" is a
    # preference over the viewer's own files. It still needs its own storage:
    # the one generic per-user preference store
    # (`user_ui_preferences`) is FK'd to `users.id`, and a Workspace client has no
    # user row. No `enterprise_` prefix — that prefix on the portal tables is
    # retained history, not a convention to extend.
    #
    # PK leads with `client_email` because the read is `WHERE client_email = ?`,
    # once per participant per turn end; the secondary index on `file_id` serves
    # the sweeper, the only reader that asks the other question. `agent_name` is
    # what makes the row follow the agent's lifecycle (`AGENT_REFS`, CASCADE) —
    # without it every dismissal outlives the share it names, invisibly.
    "portal_file_dismissals": """
        CREATE TABLE IF NOT EXISTS portal_file_dismissals (
            client_email TEXT NOT NULL,
            file_id TEXT NOT NULL,
            agent_name TEXT NOT NULL,
            dismissed_at TEXT NOT NULL,
            PRIMARY KEY (client_email, file_id)
        )
    """,

    # trinity-enterprise#465 — accept/dismiss of a Workspace suggestion, per
    # viewer + agent + suggestion. Generic name + `surface` so the post-action
    # next-step tier (OP-5) shares one dismissal model instead of growing a
    # second table. `dismissed_fingerprint` is the STATE the viewer dismissed;
    # the item returns when the state changes. `agent_name` makes the row follow
    # the agent's lifecycle (`AGENT_REFS`, CASCADE).
    "workspace_suggestion_feedback": """
        CREATE TABLE IF NOT EXISTS workspace_suggestion_feedback (
            client_email TEXT NOT NULL,
            agent_name TEXT NOT NULL,
            suggestion_key TEXT NOT NULL,
            surface TEXT NOT NULL DEFAULT 'agent',
            source TEXT,
            dismissed_at TEXT,
            dismissed_fingerprint TEXT,
            accepted_at TEXT,
            accept_count INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (client_email, agent_name, suggestion_key)
        )
    """,

    # -------------------------------------------------------------------------
    # Settings Tables
    # -------------------------------------------------------------------------
    "system_settings": """
        CREATE TABLE IF NOT EXISTS system_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """,

    # -------------------------------------------------------------------------
    # Public Links Tables
    # -------------------------------------------------------------------------
    # ent#554 — a share link for ONE canvas.
    #
    # Deliberately NOT a row in `agent_public_links`, even though that table has
    # a `type` column that looks made for this. Nothing filters on it:
    # `get_public_link_by_token` / `is_link_valid` / `routers/public.py::
    # _validate_public_link` all resolve a token whatever its type, so a canvas
    # row added there would ALSO be a working public-chat token — the exact
    # silent widening this feature's AC forbids. A separate table means a canvas
    # token cannot resolve on a chat route at all, by construction rather than
    # by every consumer remembering to check.
    "agent_canvas_shares": """
        CREATE TABLE IF NOT EXISTS agent_canvas_shares (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            canvas_id TEXT NOT NULL,
            token TEXT UNIQUE NOT NULL,
            -- 'authorized' (default) = the people who could already see this
            -- canvas; opening it requires signing in and the server re-checks
            -- access. 'public' = anyone holding the URL, an explicit separate
            -- choice. Default is the narrow one: a share must never widen the
            -- ent#438 audience model by accident.
            scope TEXT NOT NULL DEFAULT 'authorized',
            created_by TEXT,
            created_at TEXT NOT NULL,
            expires_at TEXT,
            -- Set, never deleted: a revoked link must be able to SAY it was
            -- revoked rather than 404 blankly, which it cannot do if the row
            -- is gone.
            revoked_at TEXT,
            last_viewed_at TEXT,
            view_count INTEGER NOT NULL DEFAULT 0
        )
    """,

    "agent_public_links": """
        CREATE TABLE IF NOT EXISTS agent_public_links (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            token TEXT UNIQUE NOT NULL,
            created_by TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT,
            enabled INTEGER DEFAULT 1,
            name TEXT,
            require_email INTEGER DEFAULT 0,
            type TEXT NOT NULL DEFAULT 'chat',
            FOREIGN KEY (agent_name) REFERENCES agent_ownership(agent_name) ON DELETE CASCADE,
            FOREIGN KEY (created_by) REFERENCES users(id)
        )
    """,

    "public_link_verifications": """
        CREATE TABLE IF NOT EXISTS public_link_verifications (
            id TEXT PRIMARY KEY,
            link_id TEXT NOT NULL,
            email TEXT NOT NULL,
            code TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            verified INTEGER DEFAULT 0,
            session_token TEXT,
            session_expires_at TEXT,
            FOREIGN KEY (link_id) REFERENCES agent_public_links(id) ON DELETE CASCADE
        )
    """,

    "public_link_usage": """
        CREATE TABLE IF NOT EXISTS public_link_usage (
            id TEXT PRIMARY KEY,
            link_id TEXT NOT NULL,
            email TEXT,
            ip_address TEXT,
            message_count INTEGER DEFAULT 0,
            created_at TEXT NOT NULL,
            last_used_at TEXT,
            FOREIGN KEY (link_id) REFERENCES agent_public_links(id) ON DELETE CASCADE
        )
    """,

    # -------------------------------------------------------------------------
    # Public Chat Tables
    # -------------------------------------------------------------------------
    "public_chat_sessions": """
        CREATE TABLE IF NOT EXISTS public_chat_sessions (
            id TEXT PRIMARY KEY,
            link_id TEXT NOT NULL,
            session_identifier TEXT NOT NULL,
            identifier_type TEXT NOT NULL,
            created_at TEXT NOT NULL,
            last_message_at TEXT NOT NULL,
            message_count INTEGER DEFAULT 0,
            total_cost REAL DEFAULT 0.0,
            FOREIGN KEY (link_id) REFERENCES agent_public_links(id) ON DELETE CASCADE,
            UNIQUE(link_id, session_identifier)
        )
    """,

    "public_chat_messages": """
        CREATE TABLE IF NOT EXISTS public_chat_messages (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            cost REAL,
            sender_email TEXT,
            sender_label TEXT,
            -- trinity#3402: NULL for an ordinary row. Otherwise the row is a
            -- gated request that did not run as itself, or the platform's
            -- answer to one, and is never replayed to the agent: the request
            -- id the gate raised (`gate-…`), `refused:<code>`, or `named`
            -- (written naming a gated skill, before its verdict).
            gate_hold TEXT,
            FOREIGN KEY (session_id) REFERENCES public_chat_sessions(id) ON DELETE CASCADE
        )
    """,

    "public_user_memory": """
        CREATE TABLE IF NOT EXISTS public_user_memory (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            user_email TEXT NOT NULL,
            memory_text TEXT NOT NULL DEFAULT '',
            message_count INTEGER DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(agent_name, user_email)
        )
    """,

    # ent#527 / #663: a companion's readiness (`calibrating` | `ready`) is the
    # AGENT OWNER's stamp, kept platform-side because `template.yaml`'s
    # `x-role.status` is agent-writable and the rule is that the agent never
    # flips itself. One row per agent: the current state, when, and who.
    "agent_role_readiness": """
        CREATE TABLE IF NOT EXISTS agent_role_readiness (
            agent_name TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            changed_at TEXT NOT NULL,
            changed_by TEXT NOT NULL
        )
    """,

    # ent#641 (P12): the autonomy dial's earned half — one row per (agent,
    # seat, ask class). The row records what was EARNED: the state, the
    # evidence it rests on, and `evidence_expires_at` (the EARLIEST review_by
    # of the window — evidence stops existing when its first record does).
    # Everything that can change underneath it — the instance level, the
    # agent's autonomy switch, the clock — is ANDed at READ time
    # (`services/autonomy_dial_service.live_verdict`), never written here: a
    # materialised verdict outlives its own evidence silently, and a level
    # change would otherwise be an unbounded fleet-wide write. The instance
    # LEVEL is not here at all — it is one validated `system_settings` key.
    # trinity-enterprise#1107: terms of use per instance — one row per (person,
    # terms version): the record of which text they accepted and when. A version
    # bump asks again. `door` names the invitation an optional module bound the
    # acceptance to (the ent#1054 invite door), else NULL. `users` is never
    # ALTERed for it; the text itself is a `system_settings` row with a shipped
    # default (`services/terms_defaults.py`).
    "terms_acceptances": """
        CREATE TABLE IF NOT EXISTS terms_acceptances (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            email TEXT,
            terms_version TEXT NOT NULL,
            accepted_at TEXT NOT NULL,
            door TEXT,
            actor_ip TEXT,
            UNIQUE(user_id, terms_version)
        )
    """,

    "seat_ask_class_state": """
        CREATE TABLE IF NOT EXISTS seat_ask_class_state (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            seat_email TEXT NOT NULL,
            ask_class TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'on_request',
            blocked_by TEXT NOT NULL DEFAULT '[]',
            evidence TEXT NOT NULL DEFAULT '{}',
            evidence_hash TEXT,
            evidence_expires_at TEXT,
            guard_metric TEXT NOT NULL DEFAULT 'not_assessed',
            held INTEGER NOT NULL DEFAULT 0,
            held_by TEXT,
            held_at TEXT,
            promoted_at TEXT,
            demoted_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(agent_name, seat_email, ask_class)
        )
    """,

    # ent#638 (R25): the seat-level decision record — why a thing was approved,
    # deferred or killed, by whom, on which criterion, and what would reverse
    # it. Lintable fields only (`notes` is the one prose field); a decision
    # with no alternatives is refused as a note. `expired` is never stored —
    # it is computed on read from `review_by`; correction supersedes (a new
    # row with `supersedes_id`), so history stays. `alternatives` / `cites` are
    # JSON documents in TEXT (the tables.py convention — no JSON type on
    # either engine). One home for the seat: `agent_name` × `seat_email`
    # (lower-cased), the ent#637 memory scope.
    "seat_decisions": """
        CREATE TABLE IF NOT EXISTS seat_decisions (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            seat_email TEXT NOT NULL,
            outcome TEXT NOT NULL,
            decided TEXT NOT NULL,
            alternatives TEXT NOT NULL,
            criterion TEXT NOT NULL,
            reversal TEXT NOT NULL,
            decided_by_role TEXT,
            decided_by_person TEXT NOT NULL,
            decided_at TEXT NOT NULL,
            review_by TEXT NOT NULL,
            notes TEXT,
            ask_class TEXT,
            scope TEXT NOT NULL DEFAULT 'seat',
            status TEXT NOT NULL DEFAULT 'active',
            supersedes_id TEXT,
            cites TEXT NOT NULL DEFAULT '[]',
            request_id TEXT,
            close_reason TEXT,
            closed_at TEXT,
            closed_by TEXT,
            reconfirmed_at TEXT,
            source_execution_id TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """,

    # ent#637: every agent-notes write through `POST /api/agents/{name}/user-memory`
    # records the state before and after, who triggered it (the execution's
    # `triggered_by`; `schedule` when a seat run wrote it) and the schedule, so
    # the person can see that a scheduled run touched their memory and undo it.
    # ent#419's "write history with rollback" layer, built here because that AC
    # needed it. Not keyed to `public_user_memory.id`: the memory row is created
    # on demand and may be re-created; `(agent_name, user_email)` is the identity.
    # trinity-enterprise#962: `section` says which half of the blob a row
    # changed — `notes` (the agent's write_user_memory, every row before #962)
    # or `summary` (the background summarizer, `triggered_by = 'summarizer'`).
    # For a `summary` row, `previous_notes` / `new_notes` hold the SUMMARY text;
    # readers filter on `section` (the person's list defaults to `notes`).
    "public_user_memory_writes": """
        CREATE TABLE IF NOT EXISTS public_user_memory_writes (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            user_email TEXT NOT NULL,
            execution_id TEXT,
            triggered_by TEXT NOT NULL,
            schedule_id TEXT,
            previous_notes TEXT NOT NULL DEFAULT '',
            new_notes TEXT NOT NULL DEFAULT '',
            written_at TEXT NOT NULL,
            undone_at TEXT,
            undone_by TEXT,
            section TEXT NOT NULL DEFAULT 'notes'
        )
    """,

    # trinity-enterprise#1022 (MEM-002): retrieval memory — one row per extracted
    # fact. `user_email = ''` is the AGENT scope, shared with the agent's owner;
    # every other person has their own scope. NOT NULL + '' (never NULL) so the
    # partial unique index below holds on both engines (NULL is distinct in a
    # unique index on SQLite and PostgreSQL alike). `embedding` is the fact's
    # float32 little-endian vector, L2-normalised; `text_hash` is the dedupe key.
    # Forget is a soft delete that records who, so the owner view can show it.
    "agent_memory_facts": """
        CREATE TABLE IF NOT EXISTS agent_memory_facts (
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
        )
    """,

    # trinity-enterprise#1022: the fact journal. One row per op on a fact or on a
    # candidate that never became one (add / update / delete / none / screened /
    # prune / recall / forget), keyed to the execution that did it, with the
    # candidate the extractor proposed, the text it replaced and the neighbours
    # the reconciler was shown. Append-only; pruned by age, never edited.
    "agent_memory_fact_events": """
        CREATE TABLE IF NOT EXISTS agent_memory_fact_events (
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
        )
    """,

    # -------------------------------------------------------------------------
    # Git Tables
    # -------------------------------------------------------------------------
    "agent_git_config": """
        CREATE TABLE IF NOT EXISTS agent_git_config (
            id TEXT PRIMARY KEY,
            agent_name TEXT UNIQUE NOT NULL,
            github_repo TEXT NOT NULL,
            working_branch TEXT NOT NULL,
            instance_id TEXT NOT NULL,
            source_branch TEXT DEFAULT 'main',
            source_mode INTEGER DEFAULT 0,
            created_at TEXT NOT NULL,
            last_sync_at TEXT,
            last_commit_sha TEXT,
            sync_enabled INTEGER DEFAULT 1,
            sync_paths TEXT,
            github_pat_encrypted TEXT,
            auto_sync_enabled INTEGER DEFAULT 0,
            freeze_schedules_if_sync_failing INTEGER DEFAULT 0,
            -- trinity-enterprise#703. No trailing comment on the column above the
            -- FK clause: _PG_TABLE_SUBS strips the clause only when it follows
            -- the comma directly, so a comment there breaks PostgreSQL.
            pull_sync_enabled INTEGER DEFAULT 0,
            via_token_provider INTEGER DEFAULT 0,
            FOREIGN KEY (agent_name) REFERENCES agent_ownership(agent_name)
        )
    """,

    # Sync health observability (#389 S1). One row per agent, tracks last
    # sync outcome + consecutive_failures so the dashboard can render a
    # health dot and the backend can emit operator-queue alerts.
    "agent_sync_state": """
        CREATE TABLE IF NOT EXISTS agent_sync_state (
            agent_name TEXT PRIMARY KEY,
            last_sync_at TEXT,
            last_sync_status TEXT,
            consecutive_failures INTEGER DEFAULT 0,
            last_error_summary TEXT,
            last_remote_sha_main TEXT,
            last_remote_sha_working TEXT,
            ahead_main INTEGER DEFAULT 0,
            behind_main INTEGER DEFAULT 0,
            ahead_working INTEGER DEFAULT 0,
            behind_working INTEGER DEFAULT 0,
            git_dir_bytes BIGINT,  -- #2800: int8 on PG; INTEGER affinity on SQLite
            pack_count INTEGER,
            loose_objects INTEGER,
            maintenance_failures INTEGER DEFAULT 0,
            git_stats_at TEXT,  -- #4000: when the agent last measured the three stats above
            diverged_since TEXT,
            dirty_files INTEGER,
            dirty_since TEXT,
            last_successful_push_at TEXT,
            last_pull_at TEXT,  -- trinity-enterprise#703: the container's pull cycle
            last_pull_status TEXT,
            behind_after_pull INTEGER,
            last_pull_error TEXT,
            last_successful_pull_at TEXT,
            consecutive_pull_failures INTEGER DEFAULT 0,
            consecutive_pull_skips INTEGER DEFAULT 0,
            last_check_at TEXT,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (agent_name) REFERENCES agent_ownership(agent_name)
        )
    """,

    # -------------------------------------------------------------------------
    # Skills Tables
    # -------------------------------------------------------------------------
    "agent_skills": """
        CREATE TABLE IF NOT EXISTS agent_skills (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_name TEXT NOT NULL,
            skill_name TEXT NOT NULL,
            assigned_by TEXT NOT NULL,
            assigned_at TEXT NOT NULL,
            source_id TEXT,
            delivery_status TEXT,
            assigned_by_agent TEXT,
            individual INTEGER NOT NULL DEFAULT 1,
            UNIQUE(agent_name, skill_name)
        )
    """,
    # trinity-enterprise#530 — a named skill SET assigned to an agent. The
    # members are materialised as agent_skills rows (individual = 0 unless also
    # assigned on their own); this row is what names them, so unassigning the
    # set removes only what it alone brought. `source_id` is the source the set
    # resolved from when assigned (drift is reported, not re-pointed).
    "agent_skill_sets": """
        CREATE TABLE IF NOT EXISTS agent_skill_sets (
            agent_name TEXT NOT NULL,
            set_name TEXT NOT NULL,
            source_id TEXT,
            assigned_by TEXT NOT NULL,
            assigned_by_agent TEXT,
            assigned_at TEXT NOT NULL,
            PRIMARY KEY (agent_name, set_name)
        )
    """,
    # trinity-enterprise#596 — capabilities an instance admin grants to a named
    # agent. `skills.manage` is the first: only a holder may change an agent's
    # skills (its own included). A row, not a column on agent_ownership, so who
    # granted it and when is answerable and later capabilities (ent#590, ent#341)
    # share the seam. `agent_name` is a CASCADE AgentRef (rename re-keys it,
    # delete removes it).
    "agent_capability_grants": """
        CREATE TABLE IF NOT EXISTS agent_capability_grants (
            agent_name TEXT NOT NULL,
            capability TEXT NOT NULL,
            granted_by TEXT NOT NULL,
            granted_at TEXT NOT NULL,
            PRIMARY KEY (agent_name, capability)
        )
    """,
    # abilityai/trinity-enterprise#662 — the per-skill grant over an edge: caller
    # X may run library-assigned skill Y on target Z. Without a row a peer may
    # invoke only Z's DECLARED skills. Both agent columns are CASCADE AgentRefs.
    "agent_peer_skill_grants": """
        CREATE TABLE IF NOT EXISTS agent_peer_skill_grants (
            caller_agent TEXT NOT NULL,
            target_agent TEXT NOT NULL,
            skill_name TEXT NOT NULL,
            granted_by TEXT NOT NULL,
            granted_at TEXT NOT NULL,
            PRIMARY KEY (caller_agent, target_agent, skill_name)
        )
    """,

    # ent#237: multi-source skills library. A source is one git repo the
    # platform syncs skills from; `skill_sources` replaces the single
    # `skills_library_url` setting.
    #
    # UNIQUE stays (agent_name, skill_name) — NOT (agent_name, skill_name,
    # source_id). Names are the flat namespace (ent#237 AC#4: custom-wins
    # precedence, bare names) because the agent-side identity is the directory
    # `.claude/skills/<name>/` and the ent#139 runner + ent#178 A2A card both
    # resolve by bare name. `source_id` RECORDS which source an assignment
    # resolved from so a silent cross-source swap is detectable; it is
    # deliberately NOT part of the key, which would permit two rows that
    # cannot both exist on disk.
    #
    # #2914: `delivery_status` is the durable per-assignment verdict of the
    # LAST injection that looked at this name — today only `conflict` (the
    # agent's `.claude/skills/<name>/` is agent-authored, so the platform
    # refused to write into it) or NULL (no standing conflict). Written by the
    # inject path, cleared by the inject path once the name lands; the Skills
    # tab reads it from the assignment row, because the per-injection result
    # map is session-scoped and an operator who never sees it must still see
    # the conflict.
    #
    # trinity-enterprise#529: `follows_bundled_pin` is 1 while the seeded
    # default still points where the platform put it (the seed sets it; an admin
    # change to url/ref/ref_type clears it), and the boot follow moves such a
    # row to a newer `DEFAULT_SKILL_SOURCE_REF`. `followed_from_ref` /
    # `followed_at` record the latest follow for the Settings line.
    "skill_sources": """
        CREATE TABLE IF NOT EXISTS skill_sources (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            url TEXT NOT NULL,
            ref TEXT NOT NULL DEFAULT 'main',
            ref_type TEXT NOT NULL DEFAULT 'branch',
            is_default INTEGER NOT NULL DEFAULT 0,
            enabled INTEGER NOT NULL DEFAULT 1,
            priority INTEGER NOT NULL DEFAULT 100,
            last_sync_at TEXT,
            last_sync_status TEXT,
            last_commit_sha TEXT,
            last_error TEXT,
            created_by TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            follows_bundled_pin INTEGER NOT NULL DEFAULT 0,
            followed_from_ref TEXT,
            followed_at TEXT,
            UNIQUE(url, ref)
        )
    """,

    # -------------------------------------------------------------------------
    # Tags Tables
    # -------------------------------------------------------------------------
    "agent_tags": """
        CREATE TABLE IF NOT EXISTS agent_tags (
            agent_name TEXT NOT NULL,
            tag TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (agent_name, tag),
            FOREIGN KEY (agent_name) REFERENCES agent_ownership(agent_name) ON DELETE CASCADE
        )
    """,

    # -------------------------------------------------------------------------
    # System Views Tables
    # -------------------------------------------------------------------------
    "system_views": """
        CREATE TABLE IF NOT EXISTS system_views (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            description TEXT,
            icon TEXT,
            color TEXT,
            filter_tags TEXT NOT NULL,
            owner_id TEXT NOT NULL,
            is_shared INTEGER DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (owner_id) REFERENCES users(id)
        )
    """,

    # -------------------------------------------------------------------------
    # Monitoring Tables (MON-001)
    # -------------------------------------------------------------------------
    "agent_health_checks": """
        CREATE TABLE IF NOT EXISTS agent_health_checks (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            check_type TEXT NOT NULL,
            status TEXT NOT NULL,
            container_status TEXT,
            cpu_percent REAL,
            memory_percent REAL,
            memory_mb REAL,
            restart_count INTEGER,
            oom_killed INTEGER,
            reachable INTEGER,
            latency_ms REAL,
            runtime_available INTEGER,
            claude_available INTEGER,
            context_percent REAL,
            active_executions INTEGER,
            error_rate REAL,
            error_message TEXT,
            checked_at TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """,

    "monitoring_alert_cooldowns": """
        CREATE TABLE IF NOT EXISTS monitoring_alert_cooldowns (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            condition TEXT NOT NULL,
            last_alert_at TEXT NOT NULL,
            UNIQUE(agent_name, condition)
        )
    """,

    # -------------------------------------------------------------------------
    # Dashboard History Tables (DASH-001)
    # -------------------------------------------------------------------------
    "agent_dashboard_values": """
        CREATE TABLE IF NOT EXISTS agent_dashboard_values (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            widget_key TEXT NOT NULL,
            widget_label TEXT,
            widget_type TEXT NOT NULL,
            value_numeric REAL,
            value_text TEXT,
            dashboard_mtime TEXT NOT NULL,
            captured_at TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """,

    # Dashboard cache: survives backend restarts (DASH-001)
    "agent_dashboard_cache": """
        CREATE TABLE IF NOT EXISTS agent_dashboard_cache (
            agent_name TEXT PRIMARY KEY,
            config_json TEXT NOT NULL,
            last_modified TEXT,
            updated_at TEXT NOT NULL
        )
    """,

    # -------------------------------------------------------------------------
    # Slack Integration Tables (SLACK-001)
    # -------------------------------------------------------------------------
    "slack_link_connections": """
        CREATE TABLE IF NOT EXISTS slack_link_connections (
            id TEXT PRIMARY KEY,
            link_id TEXT NOT NULL UNIQUE,
            slack_team_id TEXT NOT NULL UNIQUE,
            slack_team_name TEXT,
            slack_bot_token TEXT NOT NULL,
            connected_by TEXT NOT NULL,
            connected_at TEXT NOT NULL,
            enabled INTEGER DEFAULT 1,
            FOREIGN KEY (link_id) REFERENCES agent_public_links(id) ON DELETE CASCADE,
            FOREIGN KEY (connected_by) REFERENCES users(id)
        )
    """,

    "slack_user_verifications": """
        CREATE TABLE IF NOT EXISTS slack_user_verifications (
            id TEXT PRIMARY KEY,
            link_id TEXT NOT NULL,
            slack_user_id TEXT NOT NULL,
            slack_team_id TEXT NOT NULL,
            verified_email TEXT NOT NULL,
            verification_method TEXT NOT NULL,
            verified_at TEXT NOT NULL,
            FOREIGN KEY (link_id) REFERENCES agent_public_links(id) ON DELETE CASCADE,
            UNIQUE(link_id, slack_user_id, slack_team_id)
        )
    """,

    "slack_pending_verifications": """
        CREATE TABLE IF NOT EXISTS slack_pending_verifications (
            id TEXT PRIMARY KEY,
            link_id TEXT NOT NULL,
            slack_user_id TEXT NOT NULL,
            slack_team_id TEXT NOT NULL,
            email TEXT,
            code TEXT,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            state TEXT DEFAULT 'awaiting_email',
            FOREIGN KEY (link_id) REFERENCES agent_public_links(id) ON DELETE CASCADE
        )
    """,

    # A Slack user who confirmed an emailed code in a direct message
    # (abilityai/trinity-enterprise#1688). Only these identify an account; an
    # address from the Slack profile is never written here.
    "slack_sign_ins": """
        CREATE TABLE IF NOT EXISTS slack_sign_ins (
            team_id TEXT NOT NULL,
            slack_user_id TEXT NOT NULL,
            verified_email TEXT NOT NULL,
            verified_at TEXT NOT NULL,
            PRIMARY KEY (team_id, slack_user_id)
        )
    """,

    # -------------------------------------------------------------------------
    # Multi-Agent Slack Tables (SLACK-002)
    # -------------------------------------------------------------------------
    "slack_workspaces": """
        CREATE TABLE IF NOT EXISTS slack_workspaces (
            id TEXT PRIMARY KEY,
            team_id TEXT NOT NULL UNIQUE,
            team_name TEXT,
            bot_token TEXT NOT NULL,
            connected_by TEXT,
            connected_at TEXT NOT NULL,
            enabled INTEGER DEFAULT 1
        )
    """,

    "slack_channel_agents": """
        CREATE TABLE IF NOT EXISTS slack_channel_agents (
            id TEXT PRIMARY KEY,
            team_id TEXT NOT NULL,
            slack_channel_id TEXT NOT NULL,
            slack_channel_name TEXT,
            agent_name TEXT NOT NULL,
            is_dm_default INTEGER DEFAULT 0,
            created_by TEXT,
            created_at TEXT NOT NULL,
            -- ent#223: per-channel proactive consent. In an open Slack workspace
            -- users never authenticate, so the per-recipient email consent
            -- (agent_sharing.allow_proactive) has nobody to key on; for Slack the
            -- consent unit is the CHANNEL BINDING. Deny by default: binding an
            -- agent is not itself consent to unprompted posts.
            allow_proactive INTEGER DEFAULT 0,
            UNIQUE(team_id, slack_channel_id),
            FOREIGN KEY (agent_name) REFERENCES agent_ownership(agent_name) ON DELETE CASCADE
        )
    """,

    "slack_active_threads": """
        CREATE TABLE IF NOT EXISTS slack_active_threads (
            team_id TEXT NOT NULL,
            channel_id TEXT NOT NULL,
            thread_ts TEXT NOT NULL,
            agent_name TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (team_id, channel_id, thread_ts)
        )
    """,

    # -------------------------------------------------------------------------
    # Telegram Integration Tables (TELEGRAM-001 / TGRAM-GROUP)
    # -------------------------------------------------------------------------
    "telegram_bindings": """
        CREATE TABLE IF NOT EXISTS telegram_bindings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_name TEXT NOT NULL UNIQUE,
            bot_token_encrypted TEXT NOT NULL,
            bot_username TEXT,
            bot_id TEXT UNIQUE,
            webhook_secret TEXT NOT NULL,
            webhook_url TEXT,
            telegram_secret_token TEXT,
            last_update_id INTEGER DEFAULT 0,
            progress_indicator_enabled INTEGER DEFAULT 1,
            can_read_all_group_messages INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT
        )
    """,

    # verified_email/verified_at columns rolled in from _migrate_access_control (#311)
    "telegram_chat_links": """
        CREATE TABLE IF NOT EXISTS telegram_chat_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            binding_id INTEGER NOT NULL REFERENCES telegram_bindings(id),
            telegram_user_id TEXT NOT NULL,
            telegram_username TEXT,
            session_id TEXT,
            message_count INTEGER DEFAULT 0,
            created_at TEXT NOT NULL,
            last_active TEXT,
            verified_email TEXT,
            verified_at TEXT,
            UNIQUE(binding_id, telegram_user_id)
        )
    """,

    # verified_by_email/verified_at columns rolled in from _migrate_group_auth_mode
    "telegram_group_configs": """
        CREATE TABLE IF NOT EXISTS telegram_group_configs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            binding_id INTEGER NOT NULL REFERENCES telegram_bindings(id),
            chat_id TEXT NOT NULL,
            chat_title TEXT,
            chat_type TEXT DEFAULT 'group',
            trigger_mode TEXT DEFAULT 'mention',
            welcome_enabled INTEGER DEFAULT 0,
            welcome_text TEXT,
            is_active INTEGER DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            verified_by_email TEXT,
            verified_at TEXT,
            allow_proactive INTEGER DEFAULT 1,
            last_untagged_seen_at TEXT,
            context_enabled INTEGER DEFAULT 1
        )
    """,

    # -------------------------------------------------------------------------
    # WhatsApp Integration Tables (WHATSAPP-001 — Twilio)
    # -------------------------------------------------------------------------
    "whatsapp_bindings": """
        CREATE TABLE IF NOT EXISTS whatsapp_bindings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_name TEXT NOT NULL UNIQUE,
            account_sid TEXT NOT NULL,
            auth_token_encrypted TEXT NOT NULL,
            from_number TEXT NOT NULL,
            messaging_service_sid TEXT,
            display_name TEXT,
            is_sandbox INTEGER DEFAULT 0,
            webhook_secret TEXT NOT NULL UNIQUE,
            webhook_url TEXT,
            enabled INTEGER DEFAULT 1,
            created_by TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT
        )
    """,

    "whatsapp_chat_links": """
        CREATE TABLE IF NOT EXISTS whatsapp_chat_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            binding_id INTEGER NOT NULL REFERENCES whatsapp_bindings(id),
            wa_user_phone TEXT NOT NULL,
            wa_user_name TEXT,
            session_id TEXT,
            verified_email TEXT,
            verified_at TEXT,
            message_count INTEGER DEFAULT 0,
            last_active TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(binding_id, wa_user_phone)
        )
    """,

    # -------------------------------------------------------------------------
    # VoIP Telephony Tables (VOIP-001 — Twilio Programmable Voice, #1056)
    # -------------------------------------------------------------------------
    "voip_bindings": """
        CREATE TABLE IF NOT EXISTS voip_bindings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_name TEXT NOT NULL UNIQUE,
            account_sid TEXT NOT NULL,
            auth_token_encrypted TEXT NOT NULL,
            from_number TEXT NOT NULL,
            inbound_number TEXT,
            webhook_secret TEXT NOT NULL UNIQUE,
            webhook_url TEXT,
            daily_call_cap INTEGER DEFAULT 50,
            display_name TEXT,
            enabled INTEGER DEFAULT 1,
            created_by TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT
        )
    """,

    "voip_call_logs": """
        CREATE TABLE IF NOT EXISTS voip_call_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            call_id TEXT NOT NULL UNIQUE,
            agent_name TEXT NOT NULL,
            chat_session_id TEXT,
            to_number TEXT NOT NULL,
            direction TEXT NOT NULL DEFAULT 'outbound',
            status TEXT NOT NULL DEFAULT 'initiated',
            twilio_call_sid TEXT,
            initiated_by_user_id INTEGER,
            initiated_by_email TEXT,
            error TEXT,
            started_at TEXT NOT NULL,
            connected_at TEXT,
            ended_at TEXT,
            duration_ms INTEGER
        )
    """,

    # -------------------------------------------------------------------------
    # Subscription Rate Limit Tracking (SUB-003)
    # -------------------------------------------------------------------------
    "subscription_rate_limit_events": """
        CREATE TABLE IF NOT EXISTS subscription_rate_limit_events (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            subscription_id TEXT NOT NULL,
            error_message TEXT,
            failure_kind TEXT,
            occurred_at TEXT NOT NULL,
            FOREIGN KEY (subscription_id) REFERENCES subscription_credentials(id) ON DELETE CASCADE
        )
    """,

    # -------------------------------------------------------------------------
    # Subscription Headroom History (ent#433, extends #471)
    # -------------------------------------------------------------------------
    # One row per PROBE. #471 keeps a single last-known-good Redis snapshot per
    # subscription (overwritten every probe), so utilization TRENDS were
    # unanswerable; this is the durable half.
    #
    # Every non-skipped probe outcome is persisted, failures included as
    # status-only rows — otherwise a three-day dead token is byte-identical to
    # nobody-watching, and the "honest gaps" contract collapses.
    #
    # `utilization_pct` is nullable ON PURPOSE and independently of `status`: a
    # 429 legitimately reports `*_status='rate_limited'` with no utilization
    # figure. Readers must therefore never treat a NULL utilization as 0 — the
    # most important sample in the series is exactly the one most likely to
    # carry NULL (ent#433 read-surface contract).
    #
    # The FOREIGN KEY is DOCUMENTATION ONLY. `PRAGMA foreign_keys` is off
    # platform-wide, and `_PG_TABLE_SUBS` regex-strips every FK clause before
    # this DDL reaches PostgreSQL — the platform has zero enforced FKs. Cascade
    # is performed explicitly inside `delete_subscription`'s transaction.
    "subscription_headroom_history": """
        CREATE TABLE IF NOT EXISTS subscription_headroom_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            subscription_id TEXT NOT NULL,
            fetched_at TEXT NOT NULL,
            status TEXT NOT NULL,
            five_hour_utilization_pct REAL,
            five_hour_resets_at TEXT,
            five_hour_status TEXT,
            seven_day_utilization_pct REAL,
            seven_day_resets_at TEXT,
            seven_day_status TEXT,
            representative_claim TEXT,
            overage_status TEXT,
            unified_status TEXT,
            FOREIGN KEY (subscription_id) REFERENCES subscription_credentials(id) ON DELETE CASCADE
        )
    """,

    # -------------------------------------------------------------------------
    # Operator Queue Tables (OPS-001)
    # -------------------------------------------------------------------------
    "operator_queue": """
        CREATE TABLE IF NOT EXISTS operator_queue (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            request_id TEXT,
            type TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            priority TEXT NOT NULL DEFAULT 'medium',
            title TEXT NOT NULL,
            question TEXT NOT NULL,
            options TEXT,
            context TEXT,
            execution_id TEXT,
            created_at TEXT NOT NULL,
            expires_at TEXT,
            response TEXT,
            response_text TEXT,
            responded_by_id TEXT,
            responded_by_email TEXT,
            responded_at TEXT,
            acknowledged_at TEXT,
            cleared_at TEXT,
            addressed_to_email TEXT,
            sync_state TEXT,
            sync_detail TEXT,
            sync_updated_at TEXT,
            last_confirmed_at TEXT,
            delivery_state TEXT,
            delivery_detail TEXT,
            delivery_updated_at TEXT,
            divergence_acknowledged_at TEXT,
            disposition TEXT,
            disposed_at TEXT,
            disposed_by TEXT,
            disposed_by_email TEXT,
            disposition_reason TEXT,
            batch_id TEXT,
            raised_by TEXT,
            channel TEXT,
            to_role TEXT,
            resolved_to TEXT,
            proposal TEXT,
            supersedes_expired TEXT,
            subject TEXT,
            last_seen_at TEXT,
            replaces TEXT,
            replaced_by TEXT,
            -- abilityai/trinity-enterprise#1108 AC #4: NULL | 'pending' (agent not yet woken) | 'woken'
            wake_state TEXT,
            -- abilityai/trinity-enterprise#1367: an alert raised again (it replaced the
            -- agent's own pending alert) carries the first raise's date and a count
            first_raised_at TEXT,
            raise_count INTEGER,
            -- abilityai/trinity-enterprise#1631: the door an answer came through
            answered_via TEXT,
            -- abilityai/trinity-enterprise#1632: whose turn the agent ended its own ask in:
            -- 'user:<id>' | 'schedule:<id>' | 'nobody' | NULL (not known, or not the agent's ending)
            ended_for TEXT,
            FOREIGN KEY (responded_by_id) REFERENCES users(id)
        )
    """,

    # trinity-enterprise#751 — a request to run a gated skill, frozen while its
    # approval ask is open. The ask (operator_queue) records the DECISION; this
    # row records the EFFECT, so an approval runs the request exactly once:
    # `pending → dispatching` is a compare-and-set, and `dispatched_execution_id`
    # is UNIQUE. `request_id` is the ask's `gate-…` id (one per occurrence).
    # `dispatch` holds only the fields the approved run re-uses (a per-field
    # freeze table in services/skill_gate_service.py), never a session id.
    "skill_gate_requests": """
        CREATE TABLE IF NOT EXISTS skill_gate_requests (
            request_id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            ask_item_id TEXT,
            skills TEXT NOT NULL,
            request_text TEXT NOT NULL,
            fingerprints TEXT,
            requester_kind TEXT NOT NULL,
            requester_key TEXT NOT NULL,
            source_agent TEXT,
            requester_email TEXT,
            requester_execution_id TEXT,
            requester_mcp_key_id TEXT,
            origin_execution_id TEXT,
            triggered_by TEXT,
            dispatch TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'pending',
            state_detail TEXT,
            dispatched_execution_id TEXT UNIQUE,
            created_at TEXT NOT NULL,
            decided_at TEXT,
            dispatched_at TEXT,
            notified_at TEXT
        )
    """,

    # trinity-enterprise#753 — the per-agent skill gate map: which skills on an
    # agent need approval, and which kind of person approves. One row per
    # (agent, skill); no row = ungated. `skill_name` is stored lowercased (skill
    # names are ASCII and every matcher casefolds). `origin`: `set` (a person or
    # an orchestrator), `library_default` (the library recommends approval) or
    # `cleared` — a tombstone for a default the owner cleared, which gates
    # nothing and stops the reconcile re-applying it. `agent_name` is a CASCADE
    # AgentRef; `set_by_agent` is audit-only provenance and deliberately not.
    "agent_skill_gates": """
        CREATE TABLE IF NOT EXISTS agent_skill_gates (
            agent_name TEXT NOT NULL,
            skill_name TEXT NOT NULL,
            approver TEXT NOT NULL,
            deadline_hours INTEGER,
            origin TEXT NOT NULL,
            set_by TEXT NOT NULL,
            set_by_agent TEXT,
            set_at TEXT NOT NULL,
            PRIMARY KEY (agent_name, skill_name)
        )
    """,

    # Nevermined Payment Integration (NVM-001)
    "nevermined_agent_config": """
        CREATE TABLE IF NOT EXISTS nevermined_agent_config (
            id TEXT PRIMARY KEY,
            agent_name TEXT UNIQUE NOT NULL,
            encrypted_credentials TEXT NOT NULL,
            nvm_environment TEXT NOT NULL,
            nvm_agent_id TEXT NOT NULL,
            nvm_plan_id TEXT NOT NULL,
            credits_per_request INTEGER NOT NULL DEFAULT 1,
            enabled INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """,

    "nevermined_payment_log": """
        CREATE TABLE IF NOT EXISTS nevermined_payment_log (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            execution_id TEXT,
            action TEXT NOT NULL,
            subscriber_address TEXT,
            credits_amount INTEGER,
            tx_hash TEXT,
            remaining_balance INTEGER,
            success INTEGER NOT NULL DEFAULT 0,
            error TEXT,
            created_at TEXT NOT NULL
        )
    """,

    # Nevermined card delegation (trinity-enterprise#966). The organization is
    # a singleton (id = 'default'); its widget secret and agent API key live in
    # one AES-256-GCM envelope and are never returned by any route. Nevermined
    # holds the card and the mandate; Trinity keeps only the delegation id.
    "nevermined_organization": """
        CREATE TABLE IF NOT EXISTS nevermined_organization (
            id TEXT PRIMARY KEY,
            org_id TEXT NOT NULL,
            environment TEXT NOT NULL,
            encrypted_credentials TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            updated_by TEXT
        )
    """,

    "agent_delegations": """
        CREATE TABLE IF NOT EXISTS agent_delegations (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            delegation_id TEXT NOT NULL,
            payment_method_id TEXT,
            provider TEXT,
            environment TEXT NOT NULL,
            api_key_injected INTEGER NOT NULL DEFAULT 0,
            created_by TEXT NOT NULL,
            created_at TEXT NOT NULL,
            revoked_at TEXT,
            revoked_by TEXT,
            agent_deleted_at TEXT
        )
    """,

    # -------------------------------------------------------------------------
    # Agent Event Subscription Tables (EVT-001)
    # -------------------------------------------------------------------------
    "agent_event_subscriptions": """
        CREATE TABLE IF NOT EXISTS agent_event_subscriptions (
            id TEXT PRIMARY KEY,
            subscriber_agent TEXT NOT NULL,
            source_agent TEXT NOT NULL,
            event_type TEXT NOT NULL,
            target_message TEXT NOT NULL,
            enabled INTEGER DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            created_by TEXT NOT NULL,
            UNIQUE(subscriber_agent, source_agent, event_type)
        )
    """,

    "agent_events": """
        CREATE TABLE IF NOT EXISTS agent_events (
            id TEXT PRIMARY KEY,
            source_agent TEXT NOT NULL,
            event_type TEXT NOT NULL,
            payload TEXT,
            subscriptions_triggered INTEGER DEFAULT 0,
            created_at TEXT NOT NULL
        )
    """,

    # -------------------------------------------------------------------------
    # Access Requests (Issue #311 - Unified Channel Access Control)
    # -------------------------------------------------------------------------
    "access_requests": """
        CREATE TABLE IF NOT EXISTS access_requests (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            email TEXT NOT NULL,
            channel TEXT,
            requested_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            decided_by INTEGER,
            decided_at TEXT,
            requester_channel_id TEXT,
            requester_handle TEXT,
            requester_name TEXT,
            requester_chat_id TEXT,
            requester_thread_id TEXT,
            UNIQUE(agent_name, email)
        )
    """,

    # -------------------------------------------------------------------------
    # Channel client blocks (trinity-enterprise#21)
    # -------------------------------------------------------------------------
    "channel_client_blocks": """
        CREATE TABLE IF NOT EXISTS channel_client_blocks (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            channel TEXT NOT NULL,
            client_id TEXT NOT NULL,
            blocked_at TEXT NOT NULL,
            blocked_by_id INTEGER,
            blocked_by_email TEXT,
            reason TEXT,
            UNIQUE(agent_name, channel, client_id)
        )
    """,

    # -------------------------------------------------------------------------
    # Guardrail events (trinity-enterprise#165, GUARD-005)
    # -------------------------------------------------------------------------
    # One row per event an agent's guardrail hooks reported (a refusal, a
    # redaction, a hook error). Agent-reported attribution: `execution_id` has
    # no FK (execution rows have their own retention).
    "guardrail_events": """
        CREATE TABLE IF NOT EXISTS guardrail_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_name TEXT NOT NULL,
            event_id TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            received_at TEXT NOT NULL,
            kind TEXT NOT NULL,
            hook TEXT NOT NULL,
            tool TEXT,
            code TEXT,
            execution_id TEXT,
            details TEXT,
            UNIQUE(agent_name, event_id)
        )
    """,

    # -------------------------------------------------------------------------
    # Platform Audit Log (SEC-001 / Issue #20) — Phase 1
    # -------------------------------------------------------------------------
    # Cross-cutting append-only audit trail for agent lifecycle, auth, MCP,
    # credentials, sharing, settings, git, and system events. Distinct from
    # the Process Engine's `audit_entries` table which is workflow-specific.
    "audit_log": """
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT UNIQUE NOT NULL,
            event_type TEXT NOT NULL,
            event_action TEXT NOT NULL,
            actor_type TEXT NOT NULL,
            actor_id TEXT,
            actor_email TEXT,
            actor_ip TEXT,
            mcp_key_id TEXT,
            mcp_key_name TEXT,
            mcp_scope TEXT,
            target_type TEXT,
            target_id TEXT,
            timestamp TEXT NOT NULL,
            details TEXT,
            request_id TEXT,
            source TEXT NOT NULL,
            endpoint TEXT,
            previous_hash TEXT,
            entry_hash TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
    """,

    # -------------------------------------------------------------------------
    # Canary Invariant Harness (CANARY-001 / Issue #411 — Phase 1)
    # -------------------------------------------------------------------------
    # Continuous orchestration-invariant violations recorded by the canary
    # watcher service (`services/canary_service.py`). Each row is one fired
    # check; the row stores the invariant id, tier, severity, snapshot
    # timestamp, and a JSON `observed_state` payload specific to the
    # invariant. The service writes here every cycle and posts to a Slack
    # webhook (`CANARY_SLACK_WEBHOOK_URL`) on green→red transitions.
    "canary_violations": """
        CREATE TABLE IF NOT EXISTS canary_violations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            invariant_id TEXT NOT NULL,
            tier TEXT NOT NULL,
            severity TEXT NOT NULL,
            snapshot_time TEXT NOT NULL,
            observed_state TEXT NOT NULL,
            signal_query TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
    """,
    # -------------------------------------------------------------------------
    # Idempotency (RELIABILITY-006, #525)
    # -------------------------------------------------------------------------
    # One row per claimed (scope, key). PRIMARY KEY gives the atomic-claim
    # uniqueness; rows past the 24h TTL are purged by the cleanup service.
    "idempotency_keys": """
        CREATE TABLE IF NOT EXISTS idempotency_keys (
            scope TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            execution_id TEXT,
            status TEXT NOT NULL,
            response_snapshot TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            -- #3298: the claimer's owner token; attach/complete/release are
            -- compare-and-set on it, so a reclaimed claim's late writer is a no-op.
            claim_token TEXT,
            PRIMARY KEY (scope, idempotency_key)
        )
    """,
    # -------------------------------------------------------------------------
    # Agent compatibility results (#668)
    # -------------------------------------------------------------------------
    # Latest-snapshot-per-agent compatibility report (one row, upserted by
    # agent_name). STATIC checks are recomputed live on each read; the persisted
    # AI verdicts are merged in so AI findings show on every Overview load
    # without re-spending tokens. `checks_json` is the full last report's check
    # list. NOTE: this table is a deliberate departure from the issue's original
    # "no DB table" note — see services/compatibility/.
    "agent_compatibility_results": """
        CREATE TABLE IF NOT EXISTS agent_compatibility_results (
            agent_name TEXT PRIMARY KEY,
            overall_status TEXT NOT NULL,
            checks_json TEXT NOT NULL,
            hard_count INTEGER NOT NULL DEFAULT 0,
            soft_count INTEGER NOT NULL DEFAULT 0,
            info_count INTEGER NOT NULL DEFAULT 0,
            container_running INTEGER NOT NULL DEFAULT 0,
            ai_ran_at TEXT,
            static_ran_at TEXT,
            updated_at TEXT NOT NULL
        )
    """,

    # -------------------------------------------------------------------------
    # Declared metric registry (trinity-enterprise#477)
    # -------------------------------------------------------------------------
    # One row per metric an agent's `template.yaml metrics:` block declares,
    # reconciled on create / git pull / reset / sync-pull_first / container
    # start / explicit refresh. The template is the ONLY writer — there is no
    # operator edit surface — which is what makes an update-in-place reconcile
    # safe here where the ent#89 schedules materializer had to be skip-by-name.
    #
    # Rows are never deleted by reconcile, only RETIRED (`status`), so ent#478's
    # `metric_points` keep a definition to be interpreted against after the
    # author removes a metric from the template.
    #
    # `type_conflict` is the honest-status column for a REFUSED type change: the
    # stored `type` never changes shape under a by-name point store, so a
    # re-declared type is recorded here and surfaced by the definitions read
    # rather than silently applied or silently dropped.
    #
    # No CHECK constraints: `test_1819_rename_cascade_parity` seeds a
    # placeholder row per AGENT_REFS table from NOT NULL introspection, and a
    # `CHECK (type IN …)` would break that seed. The enums are enforced by
    # `services/template_metrics.py`, the one writer's one parser.
    "metric_definitions": """
        CREATE TABLE IF NOT EXISTS metric_definitions (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            name TEXT NOT NULL,
            type TEXT NOT NULL,
            label TEXT,
            description TEXT,
            unit TEXT,
            warning_threshold REAL,
            critical_threshold REAL,
            status_values_json TEXT,
            cadence TEXT,
            cadence_seconds INTEGER,
            direction TEXT NOT NULL DEFAULT 'neutral',
            aggregation TEXT NOT NULL DEFAULT 'last',
            dimensions_json TEXT,
            extensions_json TEXT,
            definition_hash TEXT,
            type_conflict TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            source TEXT,
            first_declared_at TEXT,
            last_synced_at TEXT,
            retired_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(agent_name, name)
        )
    """,
    # Recorded metric points (trinity-enterprise#478) — the store
    # `record_metrics` writes, one row per identity. No surrogate id: the PK IS
    # the identity `(agent_name, ts, idempotency_key)`, which keeps the
    # partition key inside the only unique constraint for the
    # month-partitioning ent#80 wants later. A different value at an existing
    # identity restates the row (ent#729): `revision` counts the corrections,
    # `recorded_at` is the write time of the value held (NULL = written before
    # ent#729; read it as `created_at`).
    # `dims` carries the `/* pg:JSONB */` marker: SQLite reads it as a comment
    # and reports TEXT, `to_postgres_table_ddl` rewrites the column to JSONB, so
    # fresh PG, upgraded PG and SQLite all converge without an ALTER.
    "metric_points": """
        CREATE TABLE IF NOT EXISTS metric_points (
            agent_name TEXT NOT NULL,
            metric TEXT NOT NULL,
            ts TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            value_numeric DOUBLE PRECISION,
            value_text TEXT,
            dims TEXT /* pg:JSONB */,
            execution_id TEXT,
            created_at TEXT NOT NULL,
            revision BIGINT NOT NULL DEFAULT 0,
            recorded_at TEXT,
            PRIMARY KEY (agent_name, ts, idempotency_key)
        )
    """,
}

# =============================================================================
# Index Definitions
# =============================================================================

INDEXES = [
    # trinity-enterprise#165 — the per-agent read, the per-execution counts and
    # the retention sweep (keyed on the server receive time).
    "CREATE INDEX IF NOT EXISTS idx_guardrail_events_agent_occurred ON guardrail_events(agent_name, occurred_at)",
    "CREATE INDEX IF NOT EXISTS idx_guardrail_events_execution ON guardrail_events(execution_id)",
    "CREATE INDEX IF NOT EXISTS idx_guardrail_events_received ON guardrail_events(received_at)",
    "CREATE INDEX IF NOT EXISTS idx_terms_acceptances_email ON terms_acceptances(email)",
    # trinity-enterprise#1107 ruling A(1): a Workspace portal session has no
    # `users` row — its row is keyed by (email, version); UNIQUE(user_id, version)
    # alone treats two NULL user_ids as distinct.
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_terms_acceptances_email_version "
    "ON terms_acceptances(email, terms_version) WHERE user_id IS NULL",
    # Core indexes
    "CREATE INDEX IF NOT EXISTS idx_users_username ON users(username)",
    "CREATE INDEX IF NOT EXISTS idx_users_auth0_sub ON users(auth0_sub)",
    "CREATE INDEX IF NOT EXISTS idx_users_email ON users(email)",
    # trinity-enterprise#720 — a sign-in email belongs to ONE account. Every
    # sign-in path resolves the account by email alone, so a duplicate is an
    # identity coin toss. Lower-cased (addresses are compared that way), NULL
    # allowed (password-only accounts, the pre-#82 placeholder).
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_unique "
    "ON users(lower(email)) WHERE email IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_agent_ownership_owner ON agent_ownership(owner_id)",
    "CREATE INDEX IF NOT EXISTS idx_agent_ownership_name ON agent_ownership(agent_name)",
    # Issue #834: partial index for the retention sweep — narrow scan to
    # rows that are actually soft-deleted, not the whole agent table.
    "CREATE INDEX IF NOT EXISTS idx_agent_ownership_deleted_at "
    "ON agent_ownership(deleted_at) WHERE deleted_at IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_agent_sharing_agent ON agent_sharing(agent_name)",
    "CREATE INDEX IF NOT EXISTS idx_agent_sharing_email ON agent_sharing(shared_with_email)",

    # MCP keys indexes
    "CREATE INDEX IF NOT EXISTS idx_mcp_keys_user ON mcp_api_keys(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_mcp_keys_hash ON mcp_api_keys(key_hash)",
    "CREATE INDEX IF NOT EXISTS idx_mcp_keys_agent ON mcp_api_keys(agent_name)",

    # Schedule indexes
    "CREATE INDEX IF NOT EXISTS idx_schedules_agent ON agent_schedules(agent_name)",
    # Issue #834 Phase 1b: partial index for retention sweep over
    # soft-deleted schedules.
    "CREATE INDEX IF NOT EXISTS idx_agent_schedules_deleted_at "
    "ON agent_schedules(deleted_at) WHERE deleted_at IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_schedules_owner ON agent_schedules(owner_id)",
    "CREATE INDEX IF NOT EXISTS idx_schedules_enabled ON agent_schedules(enabled)",

    # Execution indexes
    "CREATE INDEX IF NOT EXISTS idx_executions_schedule ON schedule_executions(schedule_id)",
    "CREATE INDEX IF NOT EXISTS idx_executions_agent ON schedule_executions(agent_name)",
    "CREATE INDEX IF NOT EXISTS idx_executions_status ON schedule_executions(status)",
    # PERF-001: Composite index for Tasks list queries
    "CREATE INDEX IF NOT EXISTS idx_executions_agent_started ON schedule_executions(agent_name, started_at DESC)",
    # ent#653: the ADMIN path of every fleet read (`agent_names=None`) has no
    # agent filter, so the composite above never applies and `ORDER BY
    # started_at DESC LIMIT n` was a full scan + sort. The trigram indexes the
    # execution search rides are PostgreSQL-only and live in Alembic
    # `0064_executions_search_indexes`; this one is portable.
    "CREATE INDEX IF NOT EXISTS idx_executions_started_at ON schedule_executions(started_at DESC)",
    # VALIDATE-001: Business status for validation results
    "CREATE INDEX IF NOT EXISTS idx_executions_business_status ON schedule_executions(business_status)",
    "CREATE INDEX IF NOT EXISTS idx_executions_validates ON schedule_executions(validates_execution_id)",
    # Issue #772: partial index drives execution_log null + row delete retention sweeps.
    # Status values match TaskExecutionStatus terminal set (fix: #862).
    "CREATE INDEX IF NOT EXISTS idx_executions_completed_terminal "
    "ON schedule_executions(completed_at) "
    "WHERE status IN ('success', 'failed', 'cancelled', 'skipped')",

    # Git config indexes
    "CREATE INDEX IF NOT EXISTS idx_git_config_agent ON agent_git_config(agent_name)",
    "CREATE INDEX IF NOT EXISTS idx_git_config_repo ON agent_git_config(github_repo)",
    # S7 Layer 2: a working branch may only be bound to one agent within a
    # given repo. Source-mode agents intentionally share a branch (e.g. every
    # reader points at `main`) so the index is partial and excludes them.
    # See src/backend/db/migrations.py::_migrate_agent_git_config_branch_ownership
    # for the operator-assisted migration path on existing databases.
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_git_config_repo_branch_unique "
    "ON agent_git_config(github_repo, working_branch) WHERE source_mode = 0",

    # Sync health state (#389 S1)
    "CREATE INDEX IF NOT EXISTS idx_sync_state_status "
    "ON agent_sync_state(last_sync_status, consecutive_failures)",

    # Chat session indexes
    "CREATE INDEX IF NOT EXISTS idx_chat_sessions_agent ON chat_sessions(agent_name)",
    "CREATE INDEX IF NOT EXISTS idx_chat_sessions_user ON chat_sessions(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_chat_sessions_status ON chat_sessions(status)",

    # Chat message indexes
    "CREATE INDEX IF NOT EXISTS idx_chat_messages_session ON chat_messages(session_id)",
    "CREATE INDEX IF NOT EXISTS idx_chat_messages_agent ON chat_messages(agent_name)",
    "CREATE INDEX IF NOT EXISTS idx_chat_messages_user ON chat_messages(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_chat_messages_timestamp ON chat_messages(timestamp)",
    "CREATE INDEX IF NOT EXISTS idx_chat_messages_subscription ON chat_messages(subscription_id, timestamp)",

    # Agent session indexes (Session tab)
    "CREATE INDEX IF NOT EXISTS idx_agent_sessions_agent_user ON agent_sessions(agent_name, user_id)",
    "CREATE INDEX IF NOT EXISTS idx_agent_sessions_status ON agent_sessions(status)",
    "CREATE INDEX IF NOT EXISTS idx_agent_session_messages_session ON agent_session_messages(session_id)",
    "CREATE INDEX IF NOT EXISTS idx_agent_session_messages_user ON agent_session_messages(user_id)",

    # Execution subscription index (SUB-004)
    "CREATE INDEX IF NOT EXISTS idx_executions_subscription ON schedule_executions(subscription_id, started_at)",

    # Activity indexes
    "CREATE INDEX IF NOT EXISTS idx_activities_agent ON agent_activities(agent_name, created_at DESC)",
    # #1265: fleet-wide timeline sorts by created_at DESC with no agent_name predicate;
    # the composite idx_activities_agent can't serve that sort, so it degraded to scan+sort.
    "CREATE INDEX IF NOT EXISTS idx_activities_created ON agent_activities(created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_activities_type ON agent_activities(activity_type)",
    "CREATE INDEX IF NOT EXISTS idx_activities_state ON agent_activities(activity_state)",
    "CREATE INDEX IF NOT EXISTS idx_activities_user ON agent_activities(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_activities_parent ON agent_activities(parent_activity_id)",
    "CREATE INDEX IF NOT EXISTS idx_activities_chat_msg ON agent_activities(related_chat_message_id)",
    "CREATE INDEX IF NOT EXISTS idx_activities_execution ON agent_activities(related_execution_id)",

    # Agent report indexes (#918)
    "CREATE INDEX IF NOT EXISTS idx_agent_reports_agent ON agent_reports(agent_name, created_at DESC)",
    # ent#438 — the agent-page read is "this agent's canvases, newest first".
    "CREATE INDEX IF NOT EXISTS idx_agent_canvases_agent ON agent_canvases(agent_name, updated_at DESC)",
    # ent#554 — the token lookup is the hot path (every view of a shared link).
    "CREATE INDEX IF NOT EXISTS idx_canvas_shares_token ON agent_canvas_shares(token)",
    "CREATE INDEX IF NOT EXISTS idx_canvas_shares_canvas ON agent_canvas_shares(agent_name, canvas_id)",
    "CREATE INDEX IF NOT EXISTS idx_agent_evaluations_agent ON agent_evaluations(agent_name, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_agent_evaluations_execution ON agent_evaluations(execution_id)",
    # ent#366 — one rating per person per thing. The UNIQUE is what makes
    # "changing your mind updates rather than appends" a property of the
    # table instead of a race between two clicks. Partial, so the millions
    # of NULL-target evaluator rows a Tier-0 pass writes are unaffected.
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_evaluations_rating_target "
    "ON agent_evaluations(evaluator, target_kind, target_id) WHERE target_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_agent_evaluations_target "
    "ON agent_evaluations(agent_name, target_kind, target_id)",
    "CREATE INDEX IF NOT EXISTS idx_agent_reports_type ON agent_reports(report_type, created_at DESC)",
    # Serves the retention sweep's `WHERE created_at < cutoff` scan (#918).
    "CREATE INDEX IF NOT EXISTS idx_agent_reports_created ON agent_reports(created_at)",
    # ent#365 — the Workspace reads by audience, and by audience+chat for the
    # inline cards. Both mirror `_migrate_report_audience`; an index created
    # only in the migration is a fresh install without it (test_schema_parity).
    "CREATE INDEX IF NOT EXISTS idx_agent_reports_audience "
    "ON agent_reports(addressed_to_email, agent_name, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_agent_reports_portal_session "
    "ON agent_reports(portal_session_id, created_at)",

    # Product-event capture (ent#184): funnel aggregation groups by event_type,
    # backfill/query orders by created_at.
    "CREATE INDEX IF NOT EXISTS idx_product_events_type_created ON product_events(event_type, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_product_events_created ON product_events(created_at)",

    # Permission indexes
    "CREATE INDEX IF NOT EXISTS idx_permissions_source ON agent_permissions(source_agent)",
    "CREATE INDEX IF NOT EXISTS idx_permissions_target ON agent_permissions(target_agent)",

    # Shared folder indexes
    "CREATE INDEX IF NOT EXISTS idx_shared_folders_expose ON agent_shared_folder_config(expose_enabled)",
    "CREATE INDEX IF NOT EXISTS idx_shared_folders_consume ON agent_shared_folder_config(consume_enabled)",

    # Shared files (outbound) indexes
    "CREATE INDEX IF NOT EXISTS idx_agent_files_agent ON agent_shared_files(agent_name)",
    "CREATE INDEX IF NOT EXISTS idx_agent_files_token ON agent_shared_files(download_token)",
    "CREATE INDEX IF NOT EXISTS idx_agent_files_expires ON agent_shared_files(expires_at) WHERE revoked_at IS NULL",
    # #2582 — the PK's leading column already serves `dismissed_file_ids(email)`;
    # this one is for the sweeper, which purges by the share id.
    "CREATE INDEX IF NOT EXISTS idx_portal_file_dismissals_file "
    "ON portal_file_dismissals(file_id)",
    # ent#465 — the PK leads with `client_email` (the read); this one serves the
    # per-agent cascade delete.
    "CREATE INDEX IF NOT EXISTS idx_workspace_suggestion_feedback_agent "
    "ON workspace_suggestion_feedback(agent_name)",

    # Public links indexes
    "CREATE INDEX IF NOT EXISTS idx_public_links_token ON agent_public_links(token)",
    "CREATE INDEX IF NOT EXISTS idx_public_links_agent ON agent_public_links(agent_name)",
    "CREATE INDEX IF NOT EXISTS idx_verifications_link ON public_link_verifications(link_id)",
    "CREATE INDEX IF NOT EXISTS idx_verifications_email ON public_link_verifications(email)",
    "CREATE INDEX IF NOT EXISTS idx_verifications_code ON public_link_verifications(code)",
    "CREATE INDEX IF NOT EXISTS idx_usage_link ON public_link_usage(link_id)",
    "CREATE INDEX IF NOT EXISTS idx_usage_ip ON public_link_usage(ip_address)",

    # Email auth indexes
    "CREATE INDEX IF NOT EXISTS idx_email_whitelist_email ON email_whitelist(email)",
    "CREATE INDEX IF NOT EXISTS idx_email_login_codes_email ON email_login_codes(email)",
    "CREATE INDEX IF NOT EXISTS idx_email_login_codes_code ON email_login_codes(code)",

    # Agent skills indexes
    "CREATE INDEX IF NOT EXISTS idx_agent_skills_agent ON agent_skills(agent_name)",
    "CREATE INDEX IF NOT EXISTS idx_agent_skills_skill ON agent_skills(skill_name)",
    "CREATE INDEX IF NOT EXISTS idx_agent_peer_skill_grants_target ON agent_peer_skill_grants(target_agent)",
    # ent#596: "which agents hold capability X" is the grant list's one read.
    "CREATE INDEX IF NOT EXISTS idx_agent_capability_grants_cap ON agent_capability_grants(capability)",
    # ent#237: resolution order for the custom-wins precedence merge.
    "CREATE INDEX IF NOT EXISTS idx_skill_sources_resolution "
    "ON skill_sources(priority, created_at) WHERE enabled = 1",
    # At most one bundled default source. Partial-unique so custom sources
    # (is_default = 0) are unconstrained; valid on both SQLite and PostgreSQL.
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_skill_sources_one_default "
    "ON skill_sources(is_default) WHERE is_default = 1",

    # Agent tags indexes
    "CREATE INDEX IF NOT EXISTS idx_agent_tags_tag ON agent_tags(tag)",
    "CREATE INDEX IF NOT EXISTS idx_agent_tags_agent ON agent_tags(agent_name)",

    # Public chat indexes
    "CREATE INDEX IF NOT EXISTS idx_public_chat_sessions_link ON public_chat_sessions(link_id)",
    "CREATE INDEX IF NOT EXISTS idx_public_chat_sessions_identifier ON public_chat_sessions(session_identifier)",
    "CREATE INDEX IF NOT EXISTS idx_public_chat_messages_session ON public_chat_messages(session_id)",

    # Public user memory indexes (MEM-001)
    "CREATE INDEX IF NOT EXISTS idx_public_user_memory_lookup ON public_user_memory(agent_name, user_email)",
    "CREATE INDEX IF NOT EXISTS idx_public_user_memory_writes_lookup ON public_user_memory_writes(agent_name, user_email, written_at)",

    # Seat decisions (ent#638)
    "CREATE INDEX IF NOT EXISTS idx_seat_decisions_seat ON seat_decisions(agent_name, seat_email, status)",
    "CREATE INDEX IF NOT EXISTS idx_seat_decisions_review ON seat_decisions(agent_name, review_by)",

    # Autonomy dial (ent#641)
    "CREATE INDEX IF NOT EXISTS idx_seat_ask_class_state_seat ON seat_ask_class_state(agent_name, seat_email)",

    # System views indexes
    "CREATE INDEX IF NOT EXISTS idx_system_views_owner ON system_views(owner_id)",

    # Monitoring indexes (MON-001)
    "CREATE INDEX IF NOT EXISTS idx_health_agent_time ON agent_health_checks(agent_name, checked_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_health_status ON agent_health_checks(status)",
    "CREATE INDEX IF NOT EXISTS idx_health_type ON agent_health_checks(check_type)",
    "CREATE INDEX IF NOT EXISTS idx_health_checked_at ON agent_health_checks(checked_at)",
    "CREATE INDEX IF NOT EXISTS idx_alert_cooldowns_agent ON monitoring_alert_cooldowns(agent_name)",

    # Dashboard history indexes (DASH-001)
    "CREATE INDEX IF NOT EXISTS idx_dashboard_values_agent_time ON agent_dashboard_values(agent_name, captured_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_dashboard_values_widget ON agent_dashboard_values(agent_name, widget_key, captured_at DESC)",

    # Slack integration indexes (SLACK-001)
    "CREATE INDEX IF NOT EXISTS idx_slack_connections_team ON slack_link_connections(slack_team_id)",
    "CREATE INDEX IF NOT EXISTS idx_slack_connections_link ON slack_link_connections(link_id)",
    "CREATE INDEX IF NOT EXISTS idx_slack_verifications_user ON slack_user_verifications(slack_user_id, slack_team_id)",
    "CREATE INDEX IF NOT EXISTS idx_slack_verifications_link ON slack_user_verifications(link_id)",
    "CREATE INDEX IF NOT EXISTS idx_slack_pending_user ON slack_pending_verifications(slack_user_id, slack_team_id)",

    # Operator queue indexes (OPS-001)
    "CREATE INDEX IF NOT EXISTS idx_operator_queue_agent ON operator_queue(agent_name)",
    "CREATE INDEX IF NOT EXISTS idx_operator_queue_status ON operator_queue(status)",
    "CREATE INDEX IF NOT EXISTS idx_operator_queue_priority ON operator_queue(priority)",
    "CREATE INDEX IF NOT EXISTS idx_operator_queue_type ON operator_queue(type)",
    "CREATE INDEX IF NOT EXISTS idx_operator_queue_created ON operator_queue(created_at DESC)",
    # #1631: agent-authored request ids only need per-agent uniqueness. The
    # platform-minted `id` (uuid) is the global handle; `request_id` carries the
    # agent's string, so two agents can reuse the same id without collision.
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_operator_queue_agent_request ON operator_queue(agent_name, request_id)",
    # #3246: a platform alert is a condition, not a message — at most ONE
    # pending row per (agent, subject). Partial: ended rows and subject-less
    # rows (agent-raised asks, gates, not-yet-migrated emitters) stay outside
    # it. Created by the migration only AFTER the backlog sweep collapsed
    # duplicates, so an install holding them upgrades cleanly.
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_operator_queue_pending_subject ON operator_queue(agent_name, subject) WHERE status = 'pending' AND subject IS NOT NULL",
    # The seam's snooze lookup reads person-ended rows by subject — a partial
    # index over pending rows cannot serve it.
    "CREATE INDEX IF NOT EXISTS idx_operator_queue_agent_subject ON operator_queue(agent_name, subject)",
    # trinity-enterprise#751 — the gate's caps count pending rows per executor
    # and per requester; the sweep reads by state.
    "CREATE INDEX IF NOT EXISTS idx_skill_gate_requests_agent_state ON skill_gate_requests(agent_name, state)",
    "CREATE INDEX IF NOT EXISTS idx_skill_gate_requests_requester ON skill_gate_requests(agent_name, requester_key, state)",
    # The reconcile sweep reads by state across agents, every poll cycle.
    "CREATE INDEX IF NOT EXISTS idx_skill_gate_requests_state ON skill_gate_requests(state, decided_at)",

    # Nevermined payment indexes (NVM-001)
    "CREATE INDEX IF NOT EXISTS idx_nvm_config_agent ON nevermined_agent_config(agent_name)",
    "CREATE INDEX IF NOT EXISTS idx_nvm_payment_log_agent ON nevermined_payment_log(agent_name, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_nvm_payment_log_execution ON nevermined_payment_log(execution_id)",
    # trinity-enterprise#966 — one active binding per agent; a deleted agent's
    # kept row is not active.
    "CREATE INDEX IF NOT EXISTS idx_agent_delegations_agent ON agent_delegations(agent_name, created_at DESC)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_delegations_active ON agent_delegations(agent_name) WHERE revoked_at IS NULL AND agent_deleted_at IS NULL",

    # Agent event subscription indexes (EVT-001)
    "CREATE INDEX IF NOT EXISTS idx_event_subs_subscriber ON agent_event_subscriptions(subscriber_agent)",
    "CREATE INDEX IF NOT EXISTS idx_event_subs_source ON agent_event_subscriptions(source_agent)",
    "CREATE INDEX IF NOT EXISTS idx_event_subs_source_type ON agent_event_subscriptions(source_agent, event_type)",
    "CREATE INDEX IF NOT EXISTS idx_events_source ON agent_events(source_agent, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_events_type ON agent_events(event_type)",

    # Access requests indexes (Issue #311)
    "CREATE INDEX IF NOT EXISTS idx_access_requests_agent ON access_requests(agent_name, status)",
    "CREATE INDEX IF NOT EXISTS idx_access_requests_email ON access_requests(email)",

    # Platform audit log indexes (SEC-001 / Issue #20 — Phase 1)
    "CREATE INDEX IF NOT EXISTS idx_audit_log_timestamp ON audit_log(timestamp DESC)",
    "CREATE INDEX IF NOT EXISTS idx_audit_log_event_type ON audit_log(event_type, timestamp DESC)",
    "CREATE INDEX IF NOT EXISTS idx_audit_log_actor ON audit_log(actor_type, actor_id, timestamp DESC)",
    "CREATE INDEX IF NOT EXISTS idx_audit_log_target ON audit_log(target_type, target_id, timestamp DESC)",
    "CREATE INDEX IF NOT EXISTS idx_audit_log_mcp_key ON audit_log(mcp_key_id, timestamp DESC)",
    "CREATE INDEX IF NOT EXISTS idx_audit_log_request ON audit_log(request_id)",

    # Declared metric registry indexes (trinity-enterprise#477) — the one read
    # the definitions API makes. UNIQUE(agent_name, name) is declared inline in
    # the DDL and is the JOIN KEY ent#478 validates points against.
    "CREATE INDEX IF NOT EXISTS idx_metric_definitions_agent_status "
    "ON metric_definitions(agent_name, status)",
    # Reads (ent#479): one agent's one series, newest first.
    "CREATE INDEX IF NOT EXISTS idx_metric_points_agent_metric_ts "
    "ON metric_points(agent_name, metric, ts DESC)",
    # The retention sweep's count + ts-range prune.
    "CREATE INDEX IF NOT EXISTS idx_metric_points_ts ON metric_points(ts)",
    # The per-agent daily write cap counts on created_at, not ts.
    "CREATE INDEX IF NOT EXISTS idx_metric_points_agent_created "
    "ON metric_points(agent_name, created_at)",

    # Canary violations indexes (CANARY-001 / Issue #411 — Phase 1)
    "CREATE INDEX IF NOT EXISTS idx_canary_violations_invariant ON canary_violations(invariant_id, snapshot_time DESC)",
    "CREATE INDEX IF NOT EXISTS idx_canary_violations_severity ON canary_violations(severity, snapshot_time DESC)",
    "CREATE INDEX IF NOT EXISTS idx_canary_violations_snapshot ON canary_violations(snapshot_time DESC)",

    # Idempotency key index (RELIABILITY-006, #525) — drives the TTL purge sweep
    "CREATE INDEX IF NOT EXISTS idx_idempotency_created ON idempotency_keys(created_at)",

    # Retrieval memory (trinity-enterprise#1022): the scope read is a range scan;
    # the partial unique index turns a two-worker duplicate into an IntegrityError
    # the writer catches, instead of a second copy of the same fact.
    "CREATE INDEX IF NOT EXISTS idx_agent_memory_facts_scope "
    "ON agent_memory_facts(agent_name, user_email, deleted_at)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_memory_facts_live_hash "
    "ON agent_memory_facts(agent_name, user_email, text_hash) WHERE deleted_at IS NULL",
    "CREATE INDEX IF NOT EXISTS idx_agent_memory_fact_events_fact "
    "ON agent_memory_fact_events(agent_name, fact_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_agent_memory_fact_events_execution "
    "ON agent_memory_fact_events(agent_name, execution_id)",

    # Subscription credentials indexes (SUB-001)
    "CREATE INDEX IF NOT EXISTS idx_subscriptions_name ON subscription_credentials(name)",
    "CREATE INDEX IF NOT EXISTS idx_subscriptions_owner ON subscription_credentials(owner_id)",

    # Notifications indexes (NOTIF-001)
    "CREATE INDEX IF NOT EXISTS idx_notifications_agent ON agent_notifications(agent_name, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_notifications_status ON agent_notifications(status)",
    "CREATE INDEX IF NOT EXISTS idx_notifications_priority ON agent_notifications(priority)",

    # Subscription rate-limit indexes (SUB-003)
    "CREATE INDEX IF NOT EXISTS idx_rate_limit_agent_sub "
    "ON subscription_rate_limit_events(agent_name, subscription_id, occurred_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_rate_limit_sub "
    "ON subscription_rate_limit_events(subscription_id, occurred_at DESC)",

    # Subscription headroom history indexes (ent#433)
    # First serves the windowed read (one subscription, a time range, newest
    # first). Second serves the retention sweep, which is subscription-agnostic
    # and would otherwise full-scan.
    "CREATE INDEX IF NOT EXISTS idx_headroom_history_sub_fetched "
    "ON subscription_headroom_history(subscription_id, fetched_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_headroom_history_fetched "
    "ON subscription_headroom_history(fetched_at)",

    # Multi-agent Slack indexes (SLACK-002)
    "CREATE INDEX IF NOT EXISTS idx_slack_channel_agents_team ON slack_channel_agents(team_id)",
    "CREATE INDEX IF NOT EXISTS idx_slack_channel_agents_agent ON slack_channel_agents(agent_name)",
    "CREATE INDEX IF NOT EXISTS idx_slack_active_threads_lookup ON slack_active_threads(team_id, channel_id, thread_ts)",

    # Telegram integration indexes (TELEGRAM-001 / TGRAM-GROUP)
    "CREATE INDEX IF NOT EXISTS idx_telegram_bindings_agent ON telegram_bindings(agent_name)",
    "CREATE INDEX IF NOT EXISTS idx_telegram_bindings_bot_id ON telegram_bindings(bot_id)",
    "CREATE INDEX IF NOT EXISTS idx_telegram_bindings_webhook ON telegram_bindings(webhook_secret)",
    "CREATE INDEX IF NOT EXISTS idx_telegram_chat_links_binding ON telegram_chat_links(binding_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_tg_group_binding_chat ON telegram_group_configs(binding_id, chat_id)",
    "CREATE INDEX IF NOT EXISTS idx_tg_group_chat_id ON telegram_group_configs(chat_id)",
    "CREATE INDEX IF NOT EXISTS idx_tg_group_active ON telegram_group_configs(is_active)",

    # WhatsApp integration indexes (WHATSAPP-001)
    "CREATE INDEX IF NOT EXISTS idx_whatsapp_bindings_agent ON whatsapp_bindings(agent_name)",
    "CREATE INDEX IF NOT EXISTS idx_whatsapp_bindings_webhook ON whatsapp_bindings(webhook_secret)",
    "CREATE INDEX IF NOT EXISTS idx_whatsapp_chat_links_binding ON whatsapp_chat_links(binding_id)",

    # VoIP telephony indexes (VOIP-001) — agent+started_at powers the daily-cap count
    "CREATE INDEX IF NOT EXISTS idx_voip_bindings_agent ON voip_bindings(agent_name)",
    "CREATE INDEX IF NOT EXISTS idx_voip_bindings_webhook ON voip_bindings(webhook_secret)",
    "CREATE INDEX IF NOT EXISTS idx_voip_call_logs_agent_started ON voip_call_logs(agent_name, started_at)",
    "CREATE INDEX IF NOT EXISTS idx_voip_call_logs_call_id ON voip_call_logs(call_id)",

    # Execution fan-out / backlog / retry partial indexes
    "CREATE INDEX IF NOT EXISTS idx_executions_fan_out ON schedule_executions(fan_out_id)",
    # #2524: the join counts non-terminal rows for one batch on every fan-out
    # terminal; the single-column index above cannot serve that without
    # reading every row of the batch.
    "CREATE INDEX IF NOT EXISTS idx_executions_fan_out_status ON schedule_executions(fan_out_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_executions_queued "
    "ON schedule_executions(agent_name, queued_at) "
    "WHERE status = 'queued'",
    # #2843: one turn per conversation at a time. The pull claim relies on the
    # IntegrityError this raises when two workers claim one conversation at once.
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_executions_one_running_turn "
    "ON schedule_executions(agent_name, conversation_key) "
    "WHERE status = 'running' AND conversation_key IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_executions_pending_retry "
    "ON schedule_executions(retry_scheduled_at) "
    "WHERE retry_scheduled_at IS NOT NULL AND status = 'pending_retry'",

    # Schedule webhook token (WEBHOOK-001 / #291)
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_schedules_webhook_token "
    "ON agent_schedules(webhook_token) WHERE webhook_token IS NOT NULL",

    # Proactive messaging share lookup (#321)
    "CREATE INDEX IF NOT EXISTS idx_agent_sharing_proactive "
    "ON agent_sharing(agent_name, shared_with_email) WHERE allow_proactive = 1",

    # Sequential agent loops (#740)
    "CREATE INDEX IF NOT EXISTS idx_loops_agent ON agent_loops(agent_name)",
    "CREATE INDEX IF NOT EXISTS idx_loops_status ON agent_loops(status)",
    "CREATE INDEX IF NOT EXISTS idx_loops_user ON agent_loops(started_by_user_id)",
    # #2523: the due-loop sweep runs every few seconds; without this it is a
    # full scan of every loop ever created.
    "CREATE INDEX IF NOT EXISTS idx_loops_next_run ON agent_loops(next_run_at)",
    "CREATE INDEX IF NOT EXISTS idx_loop_runs_loop ON agent_loop_runs(loop_id, run_number)",
    # #2523: every execution terminal looks up "is this a loop run?" here, so
    # it must be an indexed point read, not a scan of every loop run ever.
    "CREATE INDEX IF NOT EXISTS idx_loop_runs_execution ON agent_loop_runs(execution_id)",
    "CREATE INDEX IF NOT EXISTS idx_executions_loop ON schedule_executions(loop_id) "
    "WHERE loop_id IS NOT NULL",

    # Agent self-reminders (#1296)
    "CREATE INDEX IF NOT EXISTS idx_agent_reminders_agent ON agent_reminders(agent_name)",
    # Partial index covers BOTH the pending-scan and the stale-firing reclaim
    # (the reconcile reads pending ∪ firing).
    "CREATE INDEX IF NOT EXISTS idx_agent_reminders_active "
    "ON agent_reminders(fire_at) WHERE status IN ('pending', 'firing')",
    # Workspace / client portal (ent#356). Names unchanged from the enterprise
    # runner that created them, so an existing install re-runs these as no-ops.
    "CREATE INDEX IF NOT EXISTS idx_portal_messages_convo "
    "ON enterprise_portal_messages(agent_name, client_email, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_portal_sessions_convo "
    "ON enterprise_portal_sessions(agent_name, client_email, last_message_at)",
    # Per-session read (the chat view loads one thread at a time). Safe here —
    # unlike on the enterprise track, where `session_id` was added by a later
    # migration to a pre-existing table and this index had to wait for it.
    "CREATE INDEX IF NOT EXISTS idx_portal_messages_session "
    "ON enterprise_portal_messages(session_id, created_at)",
    # #3064 — the unread count's message arm (`count_unread_by_session`, every
    # 20s Workspace poll per open tab) filters on the viewer, `role =
    # 'assistant'`, the thread and `created_at` past a read cursor. Neither
    # index above leads with `client_email`, so the plan was a SCAN of every
    # message in the install. Equality columns first, then the GROUP BY key,
    # then the range column.
    "CREATE INDEX IF NOT EXISTS idx_portal_messages_unread "
    "ON enterprise_portal_messages(client_email, role, session_id, created_at)",
    # ent#523 — ONE live Main per (agent, client). This is not a performance
    # index: it is the invariant. `ensure_main_session` is reachable from two
    # request paths and runs in every uvicorn worker, so a check-then-insert
    # would race two Mains into existence for the same pair — after which
    # "the pinned first tab" has no single answer. The partial predicate is
    # what makes it work: an ARCHIVED row keeps its (agent, client) pair
    # forever (is_main flips to 0), so an unconditional unique index would
    # refuse the second Reset. Supported by both backends.
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_portal_sessions_main "
    "ON enterprise_portal_sessions(agent_name, client_email) WHERE is_main = 1",
    # Multi-agent rooms (ent#169, OSS since ent#443). Same rule as the portal
    # indexes above: names unchanged from the enterprise runner that created
    # them, so an install that already has rooms re-runs these as no-ops.
    "CREATE INDEX IF NOT EXISTS idx_rooms_status ON enterprise_rooms(status)",
    "CREATE INDEX IF NOT EXISTS idx_room_participants_room "
    "ON enterprise_room_participants(room_id)",
    "CREATE INDEX IF NOT EXISTS idx_room_participants_identity "
    "ON enterprise_room_participants(kind, identity)",
    "CREATE INDEX IF NOT EXISTS idx_room_messages_room_seq "
    "ON enterprise_room_messages(room_id, seq)",
]


# =============================================================================
# Triggers — Append-only enforcement for audit_log (SEC-001)
# =============================================================================

TRIGGERS = [
    # Block UPDATE on every audit_log row.
    """
    CREATE TRIGGER IF NOT EXISTS audit_log_no_update
    BEFORE UPDATE ON audit_log
    BEGIN
        SELECT RAISE(ABORT, 'Audit log entries cannot be modified');
    END
    """,
    # Block DELETE during the 365-day retention window.
    """
    CREATE TRIGGER IF NOT EXISTS audit_log_no_delete
    BEFORE DELETE ON audit_log
    WHEN OLD.timestamp > datetime('now', '-365 days')
    BEGIN
        SELECT RAISE(ABORT, 'Audit log entries cannot be deleted within retention period');
    END
    """,
]


# =============================================================================
# Schema Functions
# =============================================================================

def create_all_tables(cursor):
    """Create all tables. Safe to call multiple times (uses IF NOT EXISTS)."""
    for table_name, create_sql in TABLES.items():
        cursor.execute(create_sql)


def create_all_indexes(cursor):
    """Create all indexes. Safe to call multiple times (uses IF NOT EXISTS)."""
    for index_sql in INDEXES:
        cursor.execute(index_sql)


def create_all_triggers(cursor):
    """Create all triggers. Safe to call multiple times (uses IF NOT EXISTS)."""
    for trigger_sql in TRIGGERS:
        cursor.execute(trigger_sql)


def init_schema(cursor, conn):
    """Initialize complete database schema.

    Creates all tables, indexes, and triggers. Safe to call on existing database.
    """
    create_all_tables(cursor)
    create_all_indexes(cursor)
    create_all_triggers(cursor)
    conn.commit()


# =============================================================================
# PostgreSQL DDL (#300) — schema.py stays the single source of truth
# =============================================================================
#
# Rather than maintain a second hand-written schema (a fresh source of drift —
# see #655/#691/#721), we translate the SAME `TABLES`/`INDEXES` strings into
# PostgreSQL DDL. The dialect deltas are small and mechanical:
#   * INTEGER PRIMARY KEY AUTOINCREMENT  → SERIAL PRIMARY KEY
#   * DEFAULT (datetime('now')) / CURRENT_TIMESTAMP on TEXT cols
#                                        → a text-typed UTC timestamp expr
#   * the two audit_log RAISE(ABORT) triggers → PL/pgSQL equivalents
# Everything else (partial indexes, REAL, INTEGER-booleans, ON DELETE CASCADE,
# IF NOT EXISTS) is valid on both backends as-is.
#
# A FRESH PostgreSQL database created from these strings is already at head, so
# the sqlite-only PRAGMA-based migrations in db/migrations.py do NOT run on PG
# (they exist solely to upgrade pre-existing sqlite files). PostgreSQL is an
# experimental backend (#300) — start fresh.
import re as _re

# Applied in order to each CREATE TABLE string.
#
# FK stripping: the platform runs with foreign keys DISABLED on sqlite (PRAGMA
# foreign_keys is never turned on — cascades are performed in application code,
# e.g. the agent delete handler + rename_agent). Several FK declarations are
# therefore aspirational AND have mismatched column types (e.g. TEXT
# added_by → INTEGER users.id) that sqlite silently accepts but PostgreSQL
# rejects at CREATE. We strip FK constraints for PG so runtime behavior is
# identical (no enforcement on either backend). Table-level FKs are removed
# first, then any remaining inline ``REFERENCES`` column qualifiers.
_PG_TABLE_SUBS = [
    (_re.compile(
        r",\s*FOREIGN\s+KEY\s*\([^)]*\)\s*REFERENCES\s+\w+\s*\([^)]*\)"
        r"(?:\s+ON\s+DELETE\s+\w+)?(?:\s+ON\s+UPDATE\s+\w+)?",
        _re.IGNORECASE),
     ""),
    (_re.compile(
        r"\s+REFERENCES\s+\w+\s*\([^)]*\)"
        r"(?:\s+ON\s+DELETE\s+\w+)?(?:\s+ON\s+UPDATE\s+\w+)?",
        _re.IGNORECASE),
     ""),
    (_re.compile(r"INTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT", _re.IGNORECASE),
     "SERIAL PRIMARY KEY"),
    # TEXT timestamp columns whose sqlite default is datetime('now'); keep them
    # text-typed on PG so the column type is unchanged (ISO-ish space format,
    # matching sqlite's CURRENT_TIMESTAMP output).
    (_re.compile(r"DEFAULT\s+\(datetime\('now'\)\)", _re.IGNORECASE),
     "DEFAULT (to_char((now() at time zone 'utc'), 'YYYY-MM-DD HH24:MI:SS'))"),
    (_re.compile(r"DEFAULT\s+CURRENT_TIMESTAMP", _re.IGNORECASE),
     "DEFAULT (to_char((now() at time zone 'utc'), 'YYYY-MM-DD HH24:MI:SS'))"),
    # trinity-enterprise#1022: a binary column. SQLite's BLOB is BYTEA on
    # PostgreSQL; the SQLAlchemy side (`tables.py`) declares `LargeBinary`, which
    # the Alembic baseline renders the same way.
    (_re.compile(r"\bBLOB\b", _re.IGNORECASE), "BYTEA"),
    # Per-column dialect override (trinity-enterprise#478). `col TEXT /* pg:X */`
    # is a plain TEXT column with a comment on SQLite and column type X on
    # PostgreSQL. It exists so `metric_points.dims` can be the JSONB the frozen
    # schema names without an `ALTER ... USING` that would have to be repeated
    # on the fresh-PG path (`0001_baseline`) and the upgrade path separately.
    # Declared LAST so it cannot eat a marker another rule needs to see.
    (_re.compile(r"\bTEXT\s*/\*\s*pg:(\w+)\s*\*/", _re.IGNORECASE),
     r"\1"),
]


def to_postgres_table_ddl(create_sql: str) -> str:
    """Translate one sqlite CREATE TABLE string to PostgreSQL."""
    out = create_sql
    for pattern, repl in _PG_TABLE_SUBS:
        out = pattern.sub(repl, out)
    return out


# PostgreSQL equivalents of the audit_log append-only triggers (SEC-001).
# CREATE OR REPLACE TRIGGER requires PostgreSQL 14+ (we target 16).
POSTGRES_TRIGGERS = [
    """
    CREATE OR REPLACE FUNCTION audit_log_no_update_fn() RETURNS trigger AS $$
    BEGIN
        RAISE EXCEPTION 'Audit log entries cannot be modified';
    END;
    $$ LANGUAGE plpgsql
    """,
    """
    CREATE OR REPLACE TRIGGER audit_log_no_update
    BEFORE UPDATE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION audit_log_no_update_fn()
    """,
    # audit_log.timestamp is ISO-Z text (utc_now_iso). Compare lexicographically
    # against an identically-formatted cutoff — the same logic as the sqlite
    # trigger's datetime('now','-365 days') guard (Invariant #16).
    """
    CREATE OR REPLACE FUNCTION audit_log_no_delete_fn() RETURNS trigger AS $$
    BEGIN
        IF OLD.timestamp > to_char(
            (now() at time zone 'utc') - interval '365 days',
            'YYYY-MM-DD"T"HH24:MI:SS"Z"'
        ) THEN
            RAISE EXCEPTION 'Audit log entries cannot be deleted within retention period';
        END IF;
        RETURN OLD;
    END;
    $$ LANGUAGE plpgsql
    """,
    """
    CREATE OR REPLACE TRIGGER audit_log_no_delete
    BEFORE DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION audit_log_no_delete_fn()
    """,
]


def init_schema_postgres(engine) -> None:
    """Create the full schema on a PostgreSQL engine (#300, experimental).

    Idempotent: tables/indexes use IF NOT EXISTS; triggers use CREATE OR
    REPLACE. Mirrors ``init_schema`` for sqlite but emits PostgreSQL DDL.
    """
    from sqlalchemy import text

    with engine.begin() as conn:
        for create_sql in TABLES.values():
            conn.execute(text(to_postgres_table_ddl(create_sql)))
        for index_sql in INDEXES:
            conn.execute(text(index_sql))
        for trigger_sql in POSTGRES_TRIGGERS:
            conn.execute(text(trigger_sql))
