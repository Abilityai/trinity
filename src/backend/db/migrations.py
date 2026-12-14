"""
Database migrations for Trinity platform.

Each migration function handles a specific schema change.
Migrations are idempotent - safe to run multiple times.

Migration Order (as of 2026-05-07):
1. agent_sharing - Email-based sharing (from user_id)
2. schedule_executions_observability - Context/cost/tools columns
3. mcp_api_keys_agent_scope - Agent collaboration support
4. agent_ownership_system_flag - System agent protection
5. agent_ownership_platform_key - Per-agent API key control
6. agent_git_config_source_branch - GitHub source tracking
7. agent_ownership_autonomy - Autonomous scheduling control
8. agent_ownership_resource_limits - Memory/CPU configuration
9. agent_skills - Skill ID to skill_name migration
10. agent_ownership_full_capabilities - Container security settings
11. agent_ownership_read_only_mode - Code protection mode
12. agent_schedules_execution_config - Per-schedule timeout/tools
13. agent_notifications - Notification table creation
14. execution_origin_tracking - AUDIT-001 origin fields
15. execution_session_tracking - EXEC-023 session resume
16. subscription_credentials - SUB-001 subscription table
17. agent_ownership_subscription_id - SUB-001 subscription FK
18. agent_dashboard_values - DASH-001 dashboard history table
19. setup_completed_backfill - Auto-complete setup for existing installs
20. slack_integration_tables - SLACK-001 Slack integration tables
21. agent_ownership_parallel_capacity - CAPACITY-001 parallel execution slots
22. schedule_model_selection - MODEL-001 model selection for tasks/schedules
23. nevermined_tables - NVM-001 Nevermined payment integration tables
24. agent_avatar_columns - AVATAR-001 AI-generated agent avatar support
25. operator_queue_table - OPS-001 Operator Queue & Operating Room
26. agent_ownership_default_avatar - AVATAR-003 default avatar flag
27. agent_ownership_execution_timeout - TIMEOUT-001 per-agent execution timeout
28. public_user_memory_table - MEM-001 per-user persistent memory for public link agents
29. subscription_rate_limit_tracking - SUB-003 rate-limit event tracking for auto-switch
30. chat_messages_source_column - Chat message source tracking
31. agent_ownership_voice_prompt - Per-agent voice system prompt
32. slack_channel_agents - SLACK-002 channel-agent bindings
33. execution_fan_out_id - FANOUT-001 fan-out operation linkage
34. telegram_bindings - TELEGRAM-001 Telegram bot integration tables
35. subscription_usage_tracking - SUB-002 usage tracking columns
36. telegram_group_configs - TGRAM-GROUP Telegram group chat configs
37. access_control - #311 unified channel access control (access_requests, verified_email)
38. public_link_require_email_unified - #311 unified require_email flag on public links
39. email_whitelist_default_role - #314 default role on email whitelist rows
40. backlog_support - BACKLOG-001 persistent FIFO overflow store
41. scheduler_retry_support - RETRY-001 scheduler retry mechanism
42. validation_support - VALIDATE-001 post-execution business validation
43. audit_log_table - SEC-001 / #20 platform audit log
44. group_auth_mode - Telegram/Slack group auth mode
45. agent_ownership_guardrails - GUARD-001 per-agent guardrails overrides
46. agent_git_config_pat - #347 per-agent GitHub PAT support
47. proactive_messaging - #321 proactive agent-to-user messaging
48. agent_git_config_branch_ownership - Working-branch ownership tracking
49. sync_health - #389 agent_sync_state for sync health observability
50. whatsapp_bindings - WHATSAPP-001 Twilio WhatsApp integration
51. agent_schedules_webhook - WEBHOOK-001 webhook tokens for schedules
52. agent_shared_files - FILES-001 outbound file sharing
53. agent_sessions_tables - SESSION_TAB --resume-default Session tab
54. session_compact_events - Session compact event tracking
55. public_links_type - SITE-001 type column on public links (chat | site)
56. slack_bot_token_encryption - #453 encrypt Slack bot tokens at rest
57. canary_violations_table - CANARY-001 / Issue #411 invariant harness violations
58. execution_retention_index - #772 partial index on schedule_executions(completed_at)
59. execution_retry_count - #678 retry_count column for reader-race auto-retry
60. agent_compatibility_results_table - #668 latest-snapshot agent compatibility reports
61. mcp_external_access_backfill - ent#1101 existing installs keep external MCP access on
"""
import logging
import sqlite3
from datetime import datetime, timezone
from utils.helpers import utc_now_iso

logger = logging.getLogger(__name__)


def _safe_add_column(cursor, table: str, column: str, ddl: str, *, log_msg: str | None = None) -> bool:
    """Idempotent, concurrent-safe ALTER TABLE ADD COLUMN.

    Two uvicorn workers starting simultaneously can both pass the PRAGMA
    check before either commits its ALTER (#456 / #389). Catch the
    duplicate-column race and treat it as success.

    Returns True if this caller added the column, False if it was already
    present (either by a prior run or another worker winning the race).
    """
    cursor.execute(f"PRAGMA table_info({table})")
    if column in {row[1] for row in cursor.fetchall()}:
        return False
    if log_msg:
        print(log_msg)
    try:
        cursor.execute(ddl)
        return True
    except sqlite3.OperationalError as e:
        if "duplicate column name" in str(e).lower():
            return False
        raise


def _atomic_rebuild(cursor, conn, table, create_new_sql, copy_sql, *, indexes=()):
    """Atomically rebuild ``table`` via rename-swap inside an explicit transaction.

    Closes the DROP-rebuild data-loss window (#1160). Under Python's legacy
    sqlite3 isolation an *implicit* DDL statement autocommits, so the old code's
    ``DROP TABLE`` committed before the re-INSERT — a crash in between lost the
    rows permanently. An *explicit* ``BEGIN`` holds the drop and re-create in one
    transaction that rolls back cleanly on any failure, so the old table is never
    gone until the new one is committed in the same unit of work.

    ``create_new_sql`` must create ``{table}_new``; ``copy_sql`` must
    ``INSERT INTO {table}_new ... SELECT ... FROM {table}`` (copy happens
    server-side — the rows never live only in a Python list across a commit).
    ``indexes`` are CREATE INDEX statements re-run after the rename.
    """
    new = f"{table}_new"
    conn.commit()  # clear any pending implicit transaction before BEGIN
    try:
        cursor.execute("BEGIN")
        # Drop an orphan _new from a prior crashed attempt before recreating it.
        cursor.execute(f"DROP TABLE IF EXISTS {new}")
        cursor.execute(create_new_sql)
        cursor.execute(copy_sql)
        cursor.execute(f"DROP TABLE {table}")
        cursor.execute(f"ALTER TABLE {new} RENAME TO {table}")
        for idx_sql in indexes:
            cursor.execute(idx_sql)
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def run_all_migrations(cursor, conn):
    """Run all pending migrations in order. Called twice from init_database().

    First call: upgrades existing DBs (skips migrations whose target table
    doesn't exist yet on fresh install).
    Second call (after init_schema): records those fresh-install skips so the
    health check stays accurate — re-running is safe because every migration
    guards with PRAGMA table_info before mutating anything.

    Tracks applied migrations in schema_migrations table for idempotency and
    to prevent race conditions when multiple uvicorn workers start simultaneously.
    Raises on failure so the backend refuses to start with an inconsistent schema.
    """
    # Create tracking table — atomic, safe to call on every startup
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            name TEXT PRIMARY KEY,
            applied_at TEXT NOT NULL
        )
    """)
    conn.commit()

    # Fetch already-applied migrations to skip them
    cursor.execute("SELECT name FROM schema_migrations")
    applied = {row[0] for row in cursor.fetchall()}

    for name, migration_fn in MIGRATIONS:
        if name in applied:
            continue
        try:
            migration_fn(cursor, conn)
            cursor.execute(
                "INSERT OR IGNORE INTO schema_migrations (name, applied_at) VALUES (?, ?)",
                (name, datetime.now(timezone.utc).isoformat()),
            )
            conn.commit()
        except sqlite3.OperationalError as e:
            if "no such table" in str(e):
                # Target table doesn't exist yet — this is a fresh install.
                # init_schema will create it with the correct current schema.
                logger.debug("Migration %s: table not present yet, skipping (fresh install)", name)
            else:
                logger.error("Migration FAILED (%s): %s", name, e, exc_info=True)
                # Name the migration on the exception itself (#1160) so it rides
                # the crash-loop traceback, while preserving the original type.
                e.add_note(f"Trinity migration that failed: {name!r}")
                raise
        except Exception as e:
            logger.error("Migration FAILED (%s): %s", name, e, exc_info=True)
            e.add_note(f"Trinity migration that failed: {name!r}")
            raise


def migration_health(cursor):
    """Migration-completeness snapshot for the `/health` check (#1160).

    Returns ``(applied, expected, first_pending)``: how many of ``MIGRATIONS``
    are recorded in ``schema_migrations``, the total expected, and the first
    registered migration not yet recorded (``None`` when all are applied) — so a
    503 names the stuck/pending migration instead of just reporting a count.
    """
    cursor.execute("SELECT name FROM schema_migrations")
    applied_names = {row[0] for row in cursor.fetchall()}
    first_pending = next((name for name, _ in MIGRATIONS if name not in applied_names), None)
    return len(applied_names), len(MIGRATIONS), first_pending


def _migrate_agent_sharing_table(cursor, conn):
    """Migrate agent_sharing table from user_id based to email based."""
    # Check if old schema exists (with shared_with_id column)
    cursor.execute("PRAGMA table_info(agent_sharing)")
    columns = {row[1] for row in cursor.fetchall()}

    if "shared_with_id" in columns and "shared_with_email" not in columns:
        print("Migrating agent_sharing table to email-based schema...")

        # Rename-swap inside one transaction (#1160) — the copy joins users to
        # resolve emails, lowercases them, and drops NULL-email rows, exactly as
        # the previous row-by-row Python loop did (which silently skipped
        # `if share[2]`). Indexes are created by init_schema's index pass, so
        # none are recreated here (matches the prior behavior).
        _atomic_rebuild(
            cursor,
            conn,
            "agent_sharing",
            """
            CREATE TABLE agent_sharing_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                agent_name TEXT NOT NULL,
                shared_with_email TEXT NOT NULL,
                shared_by_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (shared_by_id) REFERENCES users(id),
                UNIQUE(agent_name, shared_with_email)
            )
            """,
            """
            INSERT INTO agent_sharing_new
                (agent_name, shared_with_email, shared_by_id, created_at)
            SELECT s.agent_name, lower(u.email), s.shared_by_id, s.created_at
            FROM agent_sharing s
            JOIN users u ON s.shared_with_id = u.id
            WHERE u.email IS NOT NULL AND u.email != ''
            """,
        )
        print("Migrated agent_sharing to email-based schema")


def _migrate_schedule_executions_observability(cursor, conn):
    """Add observability columns to schedule_executions table."""
    new_columns = [
        ("context_used", "INTEGER"),
        ("context_max", "INTEGER"),
        ("cost", "REAL"),
        ("tool_calls", "TEXT"),
        ("execution_log", "TEXT")  # Full Claude Code execution transcript (JSON)
    ]

    for col_name, col_type in new_columns:
        _safe_add_column(
            cursor,
            "schedule_executions",
            col_name,
            f"ALTER TABLE schedule_executions ADD COLUMN {col_name} {col_type}",
            log_msg=f"Adding {col_name} column to schedule_executions...",
        )

    conn.commit()


def _migrate_mcp_api_keys_agent_scope(cursor, conn):
    """Add agent_name and scope columns to mcp_api_keys table for agent-to-agent collaboration."""
    new_columns = [
        ("agent_name", "TEXT"),  # Which agent owns this key (NULL for user keys)
        ("scope", "TEXT DEFAULT 'user'")  # "user" or "agent"
    ]

    for col_name, col_type in new_columns:
        _safe_add_column(
            cursor,
            "mcp_api_keys",
            col_name,
            f"ALTER TABLE mcp_api_keys ADD COLUMN {col_name} {col_type}",
            log_msg=f"Adding {col_name} column to mcp_api_keys for agent collaboration...",
        )

    conn.commit()


def _migrate_agent_ownership_system_flag(cursor, conn):
    """Add is_system column to agent_ownership table for system agent protection."""
    _safe_add_column(
        cursor,
        "agent_ownership",
        "is_system",
        "ALTER TABLE agent_ownership ADD COLUMN is_system INTEGER DEFAULT 0",
        log_msg="Adding is_system column to agent_ownership for system agent protection...",
    )
    conn.commit()


def _migrate_agent_ownership_platform_key(cursor, conn):
    """Add use_platform_api_key column to agent_ownership table for per-agent API key control."""
    _safe_add_column(
        cursor,
        "agent_ownership",
        "use_platform_api_key",
        "ALTER TABLE agent_ownership ADD COLUMN use_platform_api_key INTEGER DEFAULT 1",
        log_msg="Adding use_platform_api_key column to agent_ownership for per-agent API key control...",
    )
    conn.commit()


def _migrate_agent_git_config_source_branch(cursor, conn):
    """Add source_branch and source_mode columns to agent_git_config for GitHub source tracking."""
    new_columns = [
        ("source_branch", "TEXT DEFAULT 'main'"),  # Branch to pull from
        ("source_mode", "INTEGER DEFAULT 0")  # 1 = track source branch directly, 0 = legacy working branch
    ]

    for col_name, col_type in new_columns:
        _safe_add_column(
            cursor,
            "agent_git_config",
            col_name,
            f"ALTER TABLE agent_git_config ADD COLUMN {col_name} {col_type}",
            log_msg=f"Adding {col_name} column to agent_git_config for GitHub source tracking...",
        )

    conn.commit()


def _migrate_agent_ownership_autonomy(cursor, conn):
    """Add autonomy_enabled column to agent_ownership table for autonomous scheduling control."""
    _safe_add_column(
        cursor,
        "agent_ownership",
        "autonomy_enabled",
        "ALTER TABLE agent_ownership ADD COLUMN autonomy_enabled INTEGER DEFAULT 0",
        log_msg="Adding autonomy_enabled column to agent_ownership for autonomous scheduling...",
    )
    conn.commit()


def _migrate_agent_ownership_resource_limits(cursor, conn):
    """Add memory_limit and cpu_limit columns to agent_ownership table for per-agent resource configuration."""
    new_columns = [
        ("memory_limit", "TEXT"),  # e.g., "4g", "8g", "16g"
        ("cpu_limit", "TEXT")  # e.g., "2", "4", "8"
    ]

    for col_name, col_type in new_columns:
        _safe_add_column(
            cursor,
            "agent_ownership",
            col_name,
            f"ALTER TABLE agent_ownership ADD COLUMN {col_name} {col_type}",
            log_msg=f"Adding {col_name} column to agent_ownership for resource configuration...",
        )

    conn.commit()


def _migrate_agent_ownership_full_capabilities(cursor, conn):
    """Add full_capabilities column to agent_ownership table for container security settings."""
    _safe_add_column(
        cursor,
        "agent_ownership",
        "full_capabilities",
        "ALTER TABLE agent_ownership ADD COLUMN full_capabilities INTEGER DEFAULT 0",
        log_msg="Adding full_capabilities column to agent_ownership for container security settings...",
    )
    conn.commit()


def _migrate_agent_ownership_read_only_mode(cursor, conn):
    """Add read_only_mode and read_only_config columns to agent_ownership table for code protection."""
    new_columns = [
        ("read_only_mode", "INTEGER DEFAULT 0"),  # 0 = disabled, 1 = enabled
        ("read_only_config", "TEXT")  # JSON config for blocked/allowed patterns
    ]

    for col_name, col_def in new_columns:
        _safe_add_column(
            cursor,
            "agent_ownership",
            col_name,
            f"ALTER TABLE agent_ownership ADD COLUMN {col_name} {col_def}",
            log_msg=f"Adding {col_name} column to agent_ownership for read-only mode...",
        )

    conn.commit()


def _migrate_agent_schedules_execution_config(cursor, conn):
    """Add timeout_seconds and allowed_tools columns to agent_schedules table for per-schedule execution config."""
    new_columns = [
        ("timeout_seconds", "INTEGER DEFAULT 900"),  # Default 15 minutes
        ("allowed_tools", "TEXT")  # JSON array of allowed tools, NULL = all tools
    ]

    for col_name, col_type in new_columns:
        _safe_add_column(
            cursor,
            "agent_schedules",
            col_name,
            f"ALTER TABLE agent_schedules ADD COLUMN {col_name} {col_type}",
            log_msg=f"Adding {col_name} column to agent_schedules for execution configuration...",
        )

    conn.commit()


def _migrate_agent_notifications_table(cursor, conn):
    """Create agent_notifications table if it doesn't exist (NOTIF-001)."""
    cursor.execute("""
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
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_notifications_agent ON agent_notifications(agent_name, created_at DESC)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_notifications_status ON agent_notifications(status)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_notifications_priority ON agent_notifications(priority)")
    conn.commit()


def _migrate_execution_origin_tracking(cursor, conn):
    """Add execution origin tracking columns to schedule_executions table (AUDIT-001).

    Tracks WHO triggered each execution:
    - source_user_id: User who triggered (for manual and MCP user triggers)
    - source_user_email: User email (denormalized for queries)
    - source_agent_name: Calling agent (for agent-to-agent collaboration)
    - source_mcp_key_id: MCP API key ID used (for MCP calls)
    - source_mcp_key_name: MCP API key name (denormalized)
    """
    new_columns = [
        ("source_user_id", "INTEGER"),
        ("source_user_email", "TEXT"),
        ("source_agent_name", "TEXT"),
        ("source_mcp_key_id", "TEXT"),
        ("source_mcp_key_name", "TEXT"),
    ]

    for col_name, col_type in new_columns:
        _safe_add_column(
            cursor,
            "schedule_executions",
            col_name,
            f"ALTER TABLE schedule_executions ADD COLUMN {col_name} {col_type}",
            log_msg=f"Adding {col_name} column to schedule_executions for origin tracking...",
        )

    conn.commit()


def _migrate_execution_session_tracking(cursor, conn):
    """Add claude_session_id column to schedule_executions table (EXEC-023).

    Enables "Continue Execution as Chat" feature by storing Claude Code's
    session_id, which can be used with --resume to continue the session.
    """
    _safe_add_column(
        cursor,
        "schedule_executions",
        "claude_session_id",
        "ALTER TABLE schedule_executions ADD COLUMN claude_session_id TEXT",
        log_msg="Adding claude_session_id column to schedule_executions for session resume...",
    )
    conn.commit()


def _migrate_subscription_credentials_table(cursor, conn):
    """Create subscription_credentials table (SUB-001: Claude Max/Pro Subscription Management).

    Stores encrypted OAuth credentials from Claude Max/Pro subscriptions,
    enabling centralized subscription management and assignment to agents.
    """
    cursor.execute("""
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
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_subscriptions_name ON subscription_credentials(name)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_subscriptions_owner ON subscription_credentials(owner_id)")
    conn.commit()


def _migrate_agent_ownership_subscription_id(cursor, conn):
    """Add subscription_id column to agent_ownership table (SUB-001).

    Links agents to their assigned subscription for Claude Max/Pro authentication.
    """
    _safe_add_column(
        cursor,
        "agent_ownership",
        "subscription_id",
        "ALTER TABLE agent_ownership ADD COLUMN subscription_id TEXT REFERENCES subscription_credentials(id)",
        log_msg="Adding subscription_id column to agent_ownership for subscription management...",
    )
    conn.commit()


def _migrate_agent_skills_table(cursor, conn):
    """Migrate agent_skills table if it has wrong schema (skill_id instead of skill_name)."""
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='agent_skills'")
    if not cursor.fetchone():
        return  # Table doesn't exist yet, will be created fresh

    cursor.execute("PRAGMA table_info(agent_skills)")
    columns = {row[1] for row in cursor.fetchall()}

    # Check if table has old schema (skill_id instead of skill_name)
    if "skill_id" in columns and "skill_name" not in columns:
        print("Migrating agent_skills table: renaming skill_id to skill_name...")

        # Rename-swap inside one transaction (#1160) — straight column copy
        # (skill_id -> skill_name). Recreates the two indexes the old code did.
        _atomic_rebuild(
            cursor,
            conn,
            "agent_skills",
            """
            CREATE TABLE agent_skills_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                agent_name TEXT NOT NULL,
                skill_name TEXT NOT NULL,
                assigned_by TEXT NOT NULL,
                assigned_at TEXT NOT NULL,
                UNIQUE(agent_name, skill_name)
            )
            """,
            """
            INSERT INTO agent_skills_new
                (agent_name, skill_name, assigned_by, assigned_at)
            SELECT agent_name, skill_id, assigned_by, assigned_at FROM agent_skills
            """,
            indexes=(
                "CREATE INDEX IF NOT EXISTS idx_agent_skills_agent ON agent_skills(agent_name)",
                "CREATE INDEX IF NOT EXISTS idx_agent_skills_skill ON agent_skills(skill_name)",
            ),
        )
        print("Migrated agent_skills to skill_name schema")


def _migrate_agent_dashboard_values_table(cursor, conn):
    """Create agent_dashboard_values table for dashboard history (DASH-001).

    Stores historical widget values from agent dashboards to support:
    - Sparkline visualizations showing value trends over time
    - Historical data analysis without agent being online
    - Platform metrics injection with trend calculation
    """
    cursor.execute("""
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
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_dashboard_values_agent_time ON agent_dashboard_values(agent_name, captured_at DESC)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_dashboard_values_widget ON agent_dashboard_values(agent_name, widget_key, captured_at DESC)")
    conn.commit()


def _migrate_setup_completed_backfill(cursor, conn):
    """Backfill setup_completed=true for existing installations.

    Prior to this migration, existing production deployments could have:
    - An admin user with a password hash
    - But no 'setup_completed' entry in system_settings

    This caused the setup wizard to appear on existing installations.
    This migration auto-completes setup for installations that already have
    an admin user with a password set.
    """
    from datetime import datetime

    # Check if setup_completed already exists
    cursor.execute("SELECT value FROM system_settings WHERE key = 'setup_completed'")
    existing = cursor.fetchone()

    if existing:
        # Already set, nothing to do
        return

    # Check if admin user exists with a password hash
    cursor.execute("""
        SELECT password_hash FROM users
        WHERE username = 'admin' AND password_hash IS NOT NULL AND password_hash != ''
    """)
    admin_with_password = cursor.fetchone()

    if admin_with_password:
        # Admin exists with password - mark setup as completed
        print("Backfilling setup_completed=true for existing installation with admin user...")
        cursor.execute("""
            INSERT OR REPLACE INTO system_settings (key, value, updated_at)
            VALUES ('setup_completed', 'true', ?)
        """, (utc_now_iso(),))
        conn.commit()
        print("Setup marked as completed.")


def _migrate_slack_integration_tables(cursor, conn):
    """Create Slack integration tables (SLACK-001).

    Creates three tables for Slack public link integration:
    - slack_link_connections: Links Slack workspaces to public links
    - slack_user_verifications: Tracks verified Slack users
    - slack_pending_verifications: In-progress email verifications
    """
    # Create slack_link_connections table
    cursor.execute("""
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
    """)

    # Create slack_user_verifications table
    cursor.execute("""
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
    """)

    # Create slack_pending_verifications table
    cursor.execute("""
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
    """)

    # Create indexes
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_slack_connections_team ON slack_link_connections(slack_team_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_slack_connections_link ON slack_link_connections(link_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_slack_verifications_user ON slack_user_verifications(slack_user_id, slack_team_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_slack_verifications_link ON slack_user_verifications(link_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_slack_pending_user ON slack_pending_verifications(slack_user_id, slack_team_id)")

    conn.commit()


def _migrate_agent_ownership_parallel_capacity(cursor, conn):
    """Add max_parallel_tasks column to agent_ownership table (CAPACITY-001).

    Configures per-agent parallel execution capacity for the /task endpoint.
    Range: 1-10, Default: 3.
    """
    _safe_add_column(
        cursor,
        "agent_ownership",
        "max_parallel_tasks",
        "ALTER TABLE agent_ownership ADD COLUMN max_parallel_tasks INTEGER DEFAULT 3",
        log_msg="Adding max_parallel_tasks column to agent_ownership for parallel capacity...",
    )
    conn.commit()


def _migrate_schedule_model_selection(cursor, conn):
    """Add model columns for MODEL-001: Model Selection for Tasks & Schedules.

    - agent_schedules.model: Model to use when schedule fires (NULL = agent default)
    - schedule_executions.model_used: Records which model was actually used
    """
    _safe_add_column(
        cursor,
        "agent_schedules",
        "model",
        "ALTER TABLE agent_schedules ADD COLUMN model TEXT",
        log_msg="Adding model column to agent_schedules for model selection...",
    )
    _safe_add_column(
        cursor,
        "schedule_executions",
        "model_used",
        "ALTER TABLE schedule_executions ADD COLUMN model_used TEXT",
        log_msg="Adding model_used column to schedule_executions for model audit...",
    )
    conn.commit()


def _migrate_nevermined_tables(cursor, conn):
    """Create Nevermined payment integration tables (NVM-001).

    - nevermined_agent_config: Per-agent payment configuration with encrypted NVM_API_KEY
    - nevermined_payment_log: Payment verification and settlement audit trail
    """
    cursor.execute("""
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
    """)
    cursor.execute("""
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
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_nvm_config_agent ON nevermined_agent_config(agent_name)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_nvm_payment_log_agent ON nevermined_payment_log(agent_name, created_at DESC)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_nvm_payment_log_execution ON nevermined_payment_log(execution_id)")
    conn.commit()


def _migrate_agent_avatar_columns(cursor, conn):
    """Add avatar columns to agent_ownership table (AVATAR-001).

    - avatar_identity_prompt: User's character description for avatar generation
    - avatar_updated_at: ISO timestamp for cache-busting
    """
    new_columns = [
        ("avatar_identity_prompt", "TEXT"),
        ("avatar_updated_at", "TEXT"),
    ]

    for col_name, col_type in new_columns:
        _safe_add_column(
            cursor,
            "agent_ownership",
            col_name,
            f"ALTER TABLE agent_ownership ADD COLUMN {col_name} {col_type}",
            log_msg=f"Adding {col_name} column to agent_ownership for avatar support...",
        )

    conn.commit()


def _migrate_operator_queue_table(cursor, conn):
    """Create operator_queue table for Operator Queue & Operating Room (OPS-001).

    Stores queue items from agents requesting operator input:
    approvals, questions, and alerts with response tracking.
    """
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS operator_queue (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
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
            FOREIGN KEY (responded_by_id) REFERENCES users(id)
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_operator_queue_agent ON operator_queue(agent_name)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_operator_queue_status ON operator_queue(status)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_operator_queue_priority ON operator_queue(priority)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_operator_queue_type ON operator_queue(type)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_operator_queue_created ON operator_queue(created_at DESC)")
    conn.commit()


def _migrate_agent_ownership_default_avatar(cursor, conn):
    """Add is_default_avatar column to agent_ownership table (AVATAR-003).

    Tracks whether an agent's avatar was auto-generated (default) vs custom.
    Allows re-runs to skip custom avatars and overwrite stale defaults.
    """
    _safe_add_column(
        cursor,
        "agent_ownership",
        "is_default_avatar",
        "ALTER TABLE agent_ownership ADD COLUMN is_default_avatar INTEGER DEFAULT 0",
        log_msg="Adding is_default_avatar column to agent_ownership for default avatar support...",
    )
    conn.commit()


def _migrate_agent_ownership_execution_timeout(cursor, conn):
    """Add execution_timeout_seconds column to agent_ownership table (TIMEOUT-001).

    Per-agent configurable execution timeout. All execution paths (task API, chat,
    scheduler, MCP, paid endpoints) read from this setting when no explicit timeout
    is provided. Default: 900 seconds (15 minutes).
    """
    _safe_add_column(
        cursor,
        "agent_ownership",
        "execution_timeout_seconds",
        "ALTER TABLE agent_ownership ADD COLUMN execution_timeout_seconds INTEGER DEFAULT 900",
        log_msg="Adding execution_timeout_seconds column to agent_ownership for per-agent timeout...",
    )
    conn.commit()


def _migrate_public_user_memory_table(cursor, conn):
    """Create public_user_memory table for per-user persistent memory (MEM-001).

    Stores a plain-text memory blob per (agent_name, user_email) pair,
    updated via background summarization every 5 messages.
    """
    cursor.execute("""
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
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_public_user_memory_lookup ON public_user_memory(agent_name, user_email)"
    )
    conn.commit()


def _migrate_subscription_rate_limit_tracking(cursor, conn):
    """Create subscription_rate_limit_events table (SUB-003: Auto-Switch).

    Tracks per-(agent, subscription) rate-limit events with timestamps.
    Used to determine when auto-switching should trigger (2+ consecutive events)
    and which subscriptions to skip (rate-limited within last 2 hours).
    """
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS subscription_rate_limit_events (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            subscription_id TEXT NOT NULL,
            error_message TEXT,
            occurred_at TEXT NOT NULL,
            FOREIGN KEY (subscription_id) REFERENCES subscription_credentials(id) ON DELETE CASCADE
        )
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_rate_limit_agent_sub "
        "ON subscription_rate_limit_events(agent_name, subscription_id, occurred_at DESC)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_rate_limit_sub "
        "ON subscription_rate_limit_events(subscription_id, occurred_at DESC)"
    )
    conn.commit()


def _migrate_chat_messages_source_column(cursor, conn):
    """Add source column to chat_messages (VOICE-003).

    Distinguishes voice messages from text messages.
    Values: 'text' (default), 'voice'.
    """
    _safe_add_column(
        cursor,
        "chat_messages",
        "source",
        "ALTER TABLE chat_messages ADD COLUMN source TEXT DEFAULT 'text'",
    )
    conn.commit()


def _migrate_agent_ownership_guardrails(cursor, conn):
    """Add guardrails_config column to agent_ownership (GUARD-001).

    Stores per-agent guardrail overrides (max_turns, disallowed_tools,
    extra_bash_deny, extra_path_deny) as a JSON blob. NULL means "use
    platform baseline only".
    """
    _safe_add_column(
        cursor,
        "agent_ownership",
        "guardrails_config",
        "ALTER TABLE agent_ownership ADD COLUMN guardrails_config TEXT",
    )
    conn.commit()


def _migrate_agent_ownership_circuit_breaker(cursor, conn):
    """Add circuit_breaker_enabled column to agent_ownership (RELIABILITY-007, #526).

    Per-agent opt-in for the dispatch circuit breaker. Default 0 (OFF) — a true
    opt-in canary; the global DISPATCH_BREAKER_ENABLED master switch must ALSO
    be on for the breaker to engage (D7/D11).
    """
    _safe_add_column(
        cursor,
        "agent_ownership",
        "circuit_breaker_enabled",
        "ALTER TABLE agent_ownership ADD COLUMN circuit_breaker_enabled INTEGER DEFAULT 0",
    )
    conn.commit()


def _migrate_agent_ownership_voice_prompt(cursor, conn):
    """Add voice_system_prompt column to agent_ownership (VOICE-005).

    Stores the per-agent voice personality prompt for Gemini Live API.
    """
    _safe_add_column(
        cursor,
        "agent_ownership",
        "voice_system_prompt",
        "ALTER TABLE agent_ownership ADD COLUMN voice_system_prompt TEXT",
    )
    conn.commit()

def _migrate_agent_ownership_voice_name(cursor, conn):
    """Add voice_name column to agent_ownership (#28).

    Persists the per-agent Gemini Live voice (e.g. 'Kore', 'Puck'). NULL means
    unset — the getter falls back to DEFAULT_VOICE_NAME ('Kore'), preserving the
    prior hardcoded behaviour for existing agents.
    """
    _safe_add_column(
        cursor,
        "agent_ownership",
        "voice_name",
        "ALTER TABLE agent_ownership ADD COLUMN voice_name TEXT",
    )
    conn.commit()


def _migrate_agent_ownership_public_channel_model(cursor, conn):
    """Add public_channel_model column to agent_ownership (#894).

    Per-agent model override for public-facing channels (public link, Slack/
    Telegram/WhatsApp, x402 paid chat). NULL means inherit the platform default
    model — preserving the prior behaviour for existing agents (additive, no
    backfill).
    """
    _safe_add_column(
        cursor,
        "agent_ownership",
        "public_channel_model",
        "ALTER TABLE agent_ownership ADD COLUMN public_channel_model TEXT",
    )
    conn.commit()


def _migrate_agent_ownership_public_channel_prompt(cursor, conn):
    """Add public_channel_system_prompt column to agent_ownership (#1205).

    Per-agent custom instructions appended to the system prompt for
    public-facing conversations only (public links, Slack/Telegram/WhatsApp
    channels, x402 paid chat). Text-surface counterpart of voice_system_prompt.
    """
    _safe_add_column(
        cursor,
        "agent_ownership",
        "public_channel_system_prompt",
        "ALTER TABLE agent_ownership ADD COLUMN public_channel_system_prompt TEXT",
    )
    conn.commit()


def _migrate_public_chat_messages_sender(cursor, conn):
    """Add per-message speaker attribution to public_chat_messages (#903).

    Thread-scoped Slack channel sessions drop ``sender_id`` from the session key
    so multi-participant threads share one context. Who-said-what moves onto each
    message row: ``sender_email`` (verified email, drives sender-filtered MEM-001
    summarization) + ``sender_label`` (display name for attributed history
    replay). Both nullable — pre-migration rows replay via role fallback.
    Mirrored by Alembic 0013_public_chat_messages_sender for PostgreSQL.
    """
    _safe_add_column(
        cursor,
        "public_chat_messages",
        "sender_email",
        "ALTER TABLE public_chat_messages ADD COLUMN sender_email TEXT",
    )
    _safe_add_column(
        cursor,
        "public_chat_messages",
        "sender_label",
        "ALTER TABLE public_chat_messages ADD COLUMN sender_label TEXT",
    )
    conn.commit()


def _migrate_slack_channel_agents(cursor, conn):
    """Add multi-agent Slack support: workspace table + channel-agent bindings.

    Separates workspace OAuth (one bot token per workspace) from agent routing
    (many agents per workspace, each bound to a channel).
    """
    # 1. Create slack_workspaces table (one per connected workspace)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS slack_workspaces (
            id TEXT PRIMARY KEY,
            team_id TEXT NOT NULL UNIQUE,
            team_name TEXT,
            bot_token TEXT NOT NULL,
            connected_by TEXT,
            connected_at TEXT NOT NULL,
            enabled INTEGER DEFAULT 1
        )
    """)

    # 2. Create slack_channel_agents table (channel → agent binding)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS slack_channel_agents (
            id TEXT PRIMARY KEY,
            team_id TEXT NOT NULL,
            slack_channel_id TEXT NOT NULL,
            slack_channel_name TEXT,
            agent_name TEXT NOT NULL,
            is_dm_default INTEGER DEFAULT 0,
            created_by TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(team_id, slack_channel_id),
            FOREIGN KEY (agent_name) REFERENCES agent_ownership(agent_name) ON DELETE CASCADE
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_slack_channel_agents_team ON slack_channel_agents(team_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_slack_channel_agents_agent ON slack_channel_agents(agent_name)")

    # 3. Create slack_active_threads table (tracks threads where bot responded)
    # Enables reply-without-mention in bot threads
    # TODO: Add cleanup job to delete threads older than 7 days (see slack-implementation-questions.md Q10)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS slack_active_threads (
            team_id TEXT NOT NULL,
            channel_id TEXT NOT NULL,
            thread_ts TEXT NOT NULL,
            agent_name TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (team_id, channel_id, thread_ts)
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_slack_active_threads_lookup ON slack_active_threads(team_id, channel_id, thread_ts)")

    # 3. Migrate existing data from slack_link_connections → slack_workspaces
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='slack_link_connections'")
    if cursor.fetchone():
        cursor.execute("""
            INSERT OR IGNORE INTO slack_workspaces (id, team_id, team_name, bot_token, connected_by, connected_at, enabled)
            SELECT id, slack_team_id, slack_team_name, slack_bot_token, connected_by, connected_at, enabled
            FROM slack_link_connections
        """)
        migrated = cursor.rowcount
        if migrated > 0:
            print(f"Migrated {migrated} workspace(s) from slack_link_connections to slack_workspaces")

    conn.commit()


def _migrate_subscription_usage_tracking(cursor, conn):
    """Add subscription_id and output_tokens columns for per-subscription usage tracking (SUB-004).

    - chat_messages: subscription_id (snapshotted at record time), output_tokens
    - chat_sessions: subscription_id (active when session started)
    - schedule_executions: subscription_id (snapshotted at record time)
    """
    _safe_add_column(
        cursor, "chat_messages", "subscription_id",
        "ALTER TABLE chat_messages ADD COLUMN subscription_id TEXT",
    )
    _safe_add_column(
        cursor, "chat_messages", "output_tokens",
        "ALTER TABLE chat_messages ADD COLUMN output_tokens INTEGER",
    )
    _safe_add_column(
        cursor, "chat_sessions", "subscription_id",
        "ALTER TABLE chat_sessions ADD COLUMN subscription_id TEXT",
    )
    _safe_add_column(
        cursor, "schedule_executions", "subscription_id",
        "ALTER TABLE schedule_executions ADD COLUMN subscription_id TEXT",
    )

    # Indexes for usage queries
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_chat_messages_subscription "
        "ON chat_messages(subscription_id, timestamp)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_executions_subscription "
        "ON schedule_executions(subscription_id, started_at)"
    )

    conn.commit()


def _migrate_execution_fan_out_id(cursor, conn):
    """Add fan_out_id column to schedule_executions table (FANOUT-001).

    Links individual execution records back to a parent fan-out operation
    for observability and result aggregation.
    """
    _safe_add_column(
        cursor,
        "schedule_executions",
        "fan_out_id",
        "ALTER TABLE schedule_executions ADD COLUMN fan_out_id TEXT",
        log_msg="Adding fan_out_id column to schedule_executions for fan-out linkage...",
    )
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_executions_fan_out ON schedule_executions(fan_out_id)")
    conn.commit()


def _migrate_telegram_bindings(cursor, conn):
    """Create Telegram bot binding and chat link tables (TELEGRAM-001)."""

    # 1. telegram_bindings — one bot per agent
    cursor.execute("""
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
            created_at TEXT NOT NULL,
            updated_at TEXT
        )
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_telegram_bindings_agent ON telegram_bindings(agent_name)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_telegram_bindings_bot_id ON telegram_bindings(bot_id)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_telegram_bindings_webhook ON telegram_bindings(webhook_secret)"
    )

    # 2. telegram_chat_links — tracks Telegram users per bot
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS telegram_chat_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            binding_id INTEGER NOT NULL REFERENCES telegram_bindings(id),
            telegram_user_id TEXT NOT NULL,
            telegram_username TEXT,
            session_id TEXT,
            message_count INTEGER DEFAULT 0,
            created_at TEXT NOT NULL,
            last_active TEXT,
            UNIQUE(binding_id, telegram_user_id)
        )
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_telegram_chat_links_binding ON telegram_chat_links(binding_id)"
    )

    conn.commit()


def _migrate_access_control(cursor, conn):
    """Add unified channel access control (issue #311).

    - agent_ownership: require_email (INTEGER), open_access (INTEGER)
    - telegram_chat_links: verified_email (TEXT), verified_at (TEXT)
    - access_requests: new table for pending per-agent access requests
    """
    # 1. agent_ownership columns
    _safe_add_column(
        cursor, "agent_ownership", "require_email",
        "ALTER TABLE agent_ownership ADD COLUMN require_email INTEGER DEFAULT 0",
    )
    _safe_add_column(
        cursor, "agent_ownership", "open_access",
        "ALTER TABLE agent_ownership ADD COLUMN open_access INTEGER DEFAULT 0",
    )

    # 2. telegram_chat_links columns
    _safe_add_column(
        cursor, "telegram_chat_links", "verified_email",
        "ALTER TABLE telegram_chat_links ADD COLUMN verified_email TEXT",
    )
    _safe_add_column(
        cursor, "telegram_chat_links", "verified_at",
        "ALTER TABLE telegram_chat_links ADD COLUMN verified_at TEXT",
    )

    # 3. access_requests table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS access_requests (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            email TEXT NOT NULL,
            channel TEXT,
            requested_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            decided_by INTEGER,
            decided_at TEXT,
            UNIQUE(agent_name, email)
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_access_requests_agent ON access_requests(agent_name, status)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_access_requests_email ON access_requests(email)")

    conn.commit()


def _migrate_public_link_require_email_unified(cursor, conn):
    """Unify per-link require_email into agent-level policy (follow-up to #311).

    Before: `agent_public_links.require_email` gated email verification for
    public web chat, while `agent_ownership.require_email` gated Slack/Telegram.
    Two flags, two code paths — and the agent-level Channel Access Policy UI
    falsely claimed to cover web.

    This migration ORs any legacy per-link require_email=1 into the agent's
    `agent_ownership.require_email` so existing email-required links stay
    email-required under the unified gate in routers/public.py. The per-link
    column is retained (Slack legacy connection joins still read it) but is
    no longer written or consulted by the public chat flow.
    """
    cursor.execute("""
        UPDATE agent_ownership
        SET require_email = 1
        WHERE agent_name IN (
            SELECT DISTINCT agent_name
            FROM agent_public_links
            WHERE require_email = 1
        )
    """)
    conn.commit()


def _migrate_email_whitelist_default_role(cursor, conn):
    """Add default_role column to email_whitelist (#314).

    Before: `get_or_create_email_user()` hardcoded new email users to role
    `creator`, so anyone whitelisted via access-request approval, /share, or
    the public CLI self-signup endpoint silently gained agent-creation rights.

    After: whitelist rows carry the intended role. Access-based grants default
    to `user`; only admin-initiated whitelisting can request `creator`. This
    migration sets existing rows to `'user'` — a deliberate downgrade of the
    buggy default going forward. It does NOT touch `users.role`, so users who
    have already logged in and been promoted keep their current role.
    """
    _safe_add_column(
        cursor,
        "email_whitelist",
        "default_role",
        "ALTER TABLE email_whitelist ADD COLUMN default_role TEXT NOT NULL DEFAULT 'user'",
    )
    conn.commit()


def _migrate_telegram_group_configs(cursor, conn):
    """Create Telegram group configuration table (TGRAM-GROUP)."""

    cursor.execute("""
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
            updated_at TEXT
        )
    """)
    cursor.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_tg_group_binding_chat ON telegram_group_configs(binding_id, chat_id)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_tg_group_chat_id ON telegram_group_configs(chat_id)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_tg_group_active ON telegram_group_configs(is_active)"
    )

    conn.commit()


def _migrate_backlog_support(cursor, conn):
    """BACKLOG-001: Persistent async task backlog.

    Adds:
    - schedule_executions.queued_at: ISO timestamp for FIFO ordering when status='queued'.
    - schedule_executions.backlog_metadata: JSON blob capturing full ParallelTaskRequest
      context (model, system_prompt, allowed_tools, timeout, identity, subscription, etc)
      so the drain path can reconstitute the request without re-reading auth.
    - agent_ownership.max_backlog_depth: per-agent cap on queued items (default 50, cap 200).
    - Partial index on (agent_name, queued_at) WHERE status='queued' for cheap FIFO claim.
    """
    # schedule_executions columns
    _safe_add_column(
        cursor, "schedule_executions", "queued_at",
        "ALTER TABLE schedule_executions ADD COLUMN queued_at TEXT",
    )
    _safe_add_column(
        cursor, "schedule_executions", "backlog_metadata",
        "ALTER TABLE schedule_executions ADD COLUMN backlog_metadata TEXT",
    )

    # agent_ownership column
    _safe_add_column(
        cursor, "agent_ownership", "max_backlog_depth",
        "ALTER TABLE agent_ownership ADD COLUMN max_backlog_depth INTEGER DEFAULT 50",
    )

    # Partial index for efficient FIFO claim of queued rows
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_executions_queued "
        "ON schedule_executions(agent_name, queued_at) "
        "WHERE status = 'queued'"
    )
    conn.commit()


def _migrate_scheduler_retry_support(cursor, conn):
    """RETRY-001: Scheduler retry mechanism for failed executions.

    Adds:
    - agent_schedules.max_retries: max retry attempts (0=disabled, default 0; #476 flipped from 1)
    - agent_schedules.retry_delay_seconds: delay between retries (default 60, range 30-600)
    - schedule_executions.attempt_number: which attempt this is (1 = first try)
    - schedule_executions.retry_of_execution_id: links retry to original execution
    - schedule_executions.retry_scheduled_at: when retry is scheduled (for restart recovery)

    Note: Existing schedules get max_retries=0 (opt-in) to avoid surprising behavior changes.
    New schedules also default to max_retries=0 since #476 (was 1 at migration time);
    retries amplified load during multi-hour subscription outages.
    """
    # agent_schedules columns
    # Default 0 for existing schedules (opt-in); schema default is also 0 since #476.
    _safe_add_column(
        cursor, "agent_schedules", "max_retries",
        "ALTER TABLE agent_schedules ADD COLUMN max_retries INTEGER DEFAULT 0",
    )
    _safe_add_column(
        cursor, "agent_schedules", "retry_delay_seconds",
        "ALTER TABLE agent_schedules ADD COLUMN retry_delay_seconds INTEGER DEFAULT 60",
    )

    # schedule_executions columns
    _safe_add_column(
        cursor, "schedule_executions", "attempt_number",
        "ALTER TABLE schedule_executions ADD COLUMN attempt_number INTEGER DEFAULT 1",
    )
    _safe_add_column(
        cursor, "schedule_executions", "retry_of_execution_id",
        "ALTER TABLE schedule_executions ADD COLUMN retry_of_execution_id TEXT",
    )
    _safe_add_column(
        cursor, "schedule_executions", "retry_scheduled_at",
        "ALTER TABLE schedule_executions ADD COLUMN retry_scheduled_at TEXT",
    )

    # Index for finding pending retries on startup
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_executions_pending_retry "
        "ON schedule_executions(retry_scheduled_at) "
        "WHERE retry_scheduled_at IS NOT NULL AND status = 'pending_retry'"
    )
    conn.commit()


def _migrate_validation_support(cursor, conn):
    """VALIDATE-001: Post-execution business validation.

    Adds:
    - agent_schedules.validation_enabled: enable validation for this schedule (default 0)
    - agent_schedules.validation_prompt: custom auditor instructions
    - agent_schedules.validation_timeout_seconds: timeout for validation task (default 120)
    - schedule_executions.business_status: validation result (pending_validation, validated, failed_validation, skipped)
    - schedule_executions.validated_at: when validation completed
    - schedule_executions.validation_execution_id: FK to the validation execution
    - schedule_executions.validates_execution_id: FK to execution being validated (for validation records)
    """
    # agent_schedules columns
    _safe_add_column(
        cursor, "agent_schedules", "validation_enabled",
        "ALTER TABLE agent_schedules ADD COLUMN validation_enabled INTEGER DEFAULT 0",
    )
    _safe_add_column(
        cursor, "agent_schedules", "validation_prompt",
        "ALTER TABLE agent_schedules ADD COLUMN validation_prompt TEXT",
    )
    _safe_add_column(
        cursor, "agent_schedules", "validation_timeout_seconds",
        "ALTER TABLE agent_schedules ADD COLUMN validation_timeout_seconds INTEGER DEFAULT 120",
    )

    # schedule_executions columns
    _safe_add_column(
        cursor, "schedule_executions", "business_status",
        "ALTER TABLE schedule_executions ADD COLUMN business_status TEXT",
    )
    _safe_add_column(
        cursor, "schedule_executions", "validated_at",
        "ALTER TABLE schedule_executions ADD COLUMN validated_at TEXT",
    )
    _safe_add_column(
        cursor, "schedule_executions", "validation_execution_id",
        "ALTER TABLE schedule_executions ADD COLUMN validation_execution_id TEXT",
    )
    _safe_add_column(
        cursor, "schedule_executions", "validates_execution_id",
        "ALTER TABLE schedule_executions ADD COLUMN validates_execution_id TEXT",
    )

    # Indexes for validation queries
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_executions_business_status "
        "ON schedule_executions(business_status)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_executions_validates "
        "ON schedule_executions(validates_execution_id)"
    )
    conn.commit()


def _migrate_group_auth_mode(cursor, conn):
    """Add group_auth_mode to agent_ownership and verified_by_email to telegram_group_configs.

    Supports: 'none' (default, current behavior), 'any_verified' (at least one verified member).
    """
    # Add group_auth_mode to agent_ownership
    if _safe_add_column(
        cursor, "agent_ownership", "group_auth_mode",
        "ALTER TABLE agent_ownership ADD COLUMN group_auth_mode TEXT DEFAULT 'none'",
    ):
        logger.info("Added group_auth_mode column to agent_ownership")

    # Add verified_by_email + verified_at to telegram_group_configs
    if _safe_add_column(
        cursor, "telegram_group_configs", "verified_by_email",
        "ALTER TABLE telegram_group_configs ADD COLUMN verified_by_email TEXT",
    ):
        logger.info("Added verified_by_email column to telegram_group_configs")
    if _safe_add_column(
        cursor, "telegram_group_configs", "verified_at",
        "ALTER TABLE telegram_group_configs ADD COLUMN verified_at TEXT",
    ):
        logger.info("Added verified_at column to telegram_group_configs")

    conn.commit()


# Ordered list of all migrations. Defined at module level (after all _migrate_* functions)
# so run_all_migrations and the health check can both reference it.
# IMPORTANT: append-only — never reorder or remove entries.
def _migrate_audit_log_table(cursor, conn):
    """Create audit_log table + indexes + immutability triggers (SEC-001 / Issue #20).

    Phase 1 of the platform audit trail. The table is also defined in
    db/schema.py for fresh installs; this migration handles existing installs.
    """
    cursor.execute("PRAGMA table_info(audit_log)")
    if cursor.fetchall():
        return  # already created (fresh install path)

    cursor.execute("""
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
    """)

    for ddl in [
        "CREATE INDEX IF NOT EXISTS idx_audit_log_timestamp ON audit_log(timestamp DESC)",
        "CREATE INDEX IF NOT EXISTS idx_audit_log_event_type ON audit_log(event_type, timestamp DESC)",
        "CREATE INDEX IF NOT EXISTS idx_audit_log_actor ON audit_log(actor_type, actor_id, timestamp DESC)",
        "CREATE INDEX IF NOT EXISTS idx_audit_log_target ON audit_log(target_type, target_id, timestamp DESC)",
        "CREATE INDEX IF NOT EXISTS idx_audit_log_mcp_key ON audit_log(mcp_key_id, timestamp DESC)",
        "CREATE INDEX IF NOT EXISTS idx_audit_log_request ON audit_log(request_id)",
        # Append-only enforcement: block UPDATE on every row, block DELETE within
        # the 365-day retention window. Operators can purge stale entries after
        # retention via a one-off script that drops the trigger.
        """
        CREATE TRIGGER IF NOT EXISTS audit_log_no_update
        BEFORE UPDATE ON audit_log
        BEGIN
            SELECT RAISE(ABORT, 'Audit log entries cannot be modified');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS audit_log_no_delete
        BEFORE DELETE ON audit_log
        WHEN OLD.timestamp > datetime('now', '-365 days')
        BEGIN
            SELECT RAISE(ABORT, 'Audit log entries cannot be deleted within retention period');
        END
        """,
    ]:
        cursor.execute(ddl)

    conn.commit()
    print("Created audit_log table with indexes and immutability triggers (SEC-001)")


def _migrate_agent_git_config_pat(cursor, conn):
    """Add github_pat_encrypted column to agent_git_config for per-agent GitHub PAT (#347)."""
    _safe_add_column(
        cursor,
        "agent_git_config",
        "github_pat_encrypted",
        "ALTER TABLE agent_git_config ADD COLUMN github_pat_encrypted TEXT",
        log_msg="Adding github_pat_encrypted column to agent_git_config for per-agent GitHub PAT...",
    )
    conn.commit()


def _migrate_sync_health(cursor, conn):
    """Issue #389 (S1): create agent_sync_state + new columns on agent_git_config.

    - agent_sync_state table holds per-agent sync outcome, counters, SHAs.
    - agent_git_config gets auto_sync_enabled and freeze_schedules_if_sync_failing
      so operators can opt in to the 15-min heartbeat and pause schedules when
      sync breaks.
    Idempotent and concurrent-safe: ALTER TABLE goes through _safe_add_column
    which catches the duplicate-column race between workers (#456); CREATE
    TABLE uses IF NOT EXISTS, which SQLite handles atomically.
    """
    # 1. New columns on agent_git_config
    _safe_add_column(
        cursor,
        "agent_git_config",
        "auto_sync_enabled",
        "ALTER TABLE agent_git_config ADD COLUMN auto_sync_enabled INTEGER DEFAULT 0",
        log_msg="Adding auto_sync_enabled column to agent_git_config for auto-sync cadence (#389)...",
    )
    _safe_add_column(
        cursor,
        "agent_git_config",
        "freeze_schedules_if_sync_failing",
        "ALTER TABLE agent_git_config ADD COLUMN freeze_schedules_if_sync_failing INTEGER DEFAULT 0",
        log_msg="Adding freeze_schedules_if_sync_failing column to agent_git_config (#389)...",
    )

    # 2. New agent_sync_state table (CREATE TABLE IF NOT EXISTS is atomic)
    cursor.execute(
        """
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
            last_check_at TEXT,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (agent_name) REFERENCES agent_ownership(agent_name)
        )
        """
    )

    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_sync_state_status "
        "ON agent_sync_state(last_sync_status, consecutive_failures)"
    )

    conn.commit()


def _migrate_proactive_messaging(cursor, conn):
    """Add allow_proactive column to agent_sharing for proactive messaging consent (#321).

    Users must explicitly opt-in to receive proactive messages from agents.
    Default is 0 (no proactive messages allowed).
    """
    _safe_add_column(
        cursor,
        "agent_sharing",
        "allow_proactive",
        "ALTER TABLE agent_sharing ADD COLUMN allow_proactive INTEGER DEFAULT 0",
        log_msg="Adding allow_proactive column to agent_sharing for proactive messaging consent...",
    )

    # Create index for efficient lookup of proactive-enabled shares
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_sharing_proactive "
        "ON agent_sharing(agent_name, shared_with_email) WHERE allow_proactive = 1"
    )

    conn.commit()


def _find_duplicate_working_branches(cursor):
    """Return groups of (github_repo, working_branch) pairs bound to >1 agent
    with source_mode=0.

    S7 Layer 2 pre-flight. Duplicates here are the exact bug the 2026-04-17
    alpaca incident was caused by, and they block the UNIQUE index from
    being created on an existing database. The migration surfaces them so
    an operator can rebind the losing agent to a fresh working branch
    before re-running.

    Returns:
        List of dicts: ``{github_repo, working_branch, agent_names}``.
        Empty list if no duplicates.
    """
    cursor.execute(
        """
        SELECT github_repo, working_branch, GROUP_CONCAT(agent_name, ',') AS agents,
               COUNT(*) AS n
        FROM agent_git_config
        WHERE source_mode = 0
        GROUP BY github_repo, working_branch
        HAVING n > 1
        ORDER BY github_repo, working_branch
        """
    )
    rows = cursor.fetchall()

    duplicates = []
    for row in rows:
        github_repo = row[0] if not hasattr(row, "keys") else row["github_repo"]
        working_branch = row[1] if not hasattr(row, "keys") else row["working_branch"]
        agents_csv = row[2] if not hasattr(row, "keys") else row["agents"]
        agent_names = sorted(agents_csv.split(",")) if agents_csv else []
        duplicates.append(
            {
                "github_repo": github_repo,
                "working_branch": working_branch,
                "agent_names": agent_names,
            }
        )
    return duplicates


def _migrate_whatsapp_bindings(cursor, conn):
    """Create WhatsApp (Twilio) channel tables (WHATSAPP-001).

    - whatsapp_bindings: one Twilio sender per agent (AccountSid + encrypted AuthToken + from_number).
    - whatsapp_chat_links: WhatsApp user phone → session map, includes verified_email for unified
      access control (#311). Columns added up-front so Phase 2 is additive code only.
    """
    cursor.execute("""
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
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_whatsapp_bindings_agent ON whatsapp_bindings(agent_name)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_whatsapp_bindings_webhook ON whatsapp_bindings(webhook_secret)"
    )

    cursor.execute("""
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
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_whatsapp_chat_links_binding ON whatsapp_chat_links(binding_id)"
    )

    conn.commit()


def _migrate_voip_tables(cursor, conn):
    """Create VoIP telephony tables (VOIP-001, #1056 — Phase 1).

    - voip_bindings: one Twilio voice sender per agent (AccountSid + encrypted
      AuthToken + from_number + per-binding daily_call_cap). Separate from
      whatsapp_bindings — voice and messaging are different Twilio products.
      `inbound_number` is shipped up-front (nullable) so Phase 2 is additive.
    - voip_call_logs: one row per outbound call; (agent_name, started_at) index
      backs the durable daily-cap count and seeds Phase 3 observability.
    """
    cursor.execute("""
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
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_voip_bindings_agent ON voip_bindings(agent_name)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_voip_bindings_webhook ON voip_bindings(webhook_secret)"
    )

    cursor.execute("""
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
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_voip_call_logs_agent_started "
        "ON voip_call_logs(agent_name, started_at)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_voip_call_logs_call_id ON voip_call_logs(call_id)"
    )

    conn.commit()


def _migrate_agent_git_config_branch_ownership(cursor, conn):
    """Add partial UNIQUE index to agent_git_config enforcing branch ownership (S7 Layer 2 / #382).

    Enforces ``UNIQUE(github_repo, working_branch) WHERE source_mode = 0``,
    which makes it impossible for two working-branch agents to be bound to
    the same (repo, branch) pair. Source-mode agents intentionally share
    branches (e.g. every reader pointing at ``main``) and are excluded from
    the constraint.

    Pre-flight: if the database already contains duplicate bindings (e.g.
    from the 2026-04-17 alpaca incident), the migration refuses to create
    the index and raises with an actionable error that names every
    offending row. The operator must rebind duplicates to fresh working
    branches (via the UI / MCP ``initialize_github_sync`` flow) before
    re-running. We never auto-delete rows — that would mask the bug.
    """
    # Idempotency: skip if the index is already present.
    cursor.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='index' AND name='idx_git_config_repo_branch_unique'"
    )
    if cursor.fetchone():
        return

    duplicates = _find_duplicate_working_branches(cursor)
    if duplicates:
        report_lines = [
            "Cannot enforce S7 branch-ownership UNIQUE index — "
            "found existing duplicate bindings:",
        ]
        for group in duplicates:
            report_lines.append(
                f"  - repo={group['github_repo']!r} "
                f"branch={group['working_branch']!r} "
                f"agents={group['agent_names']}"
            )
            # Also log each individual agent name so tests / log search
            # can find them easily.
            for agent in group["agent_names"]:
                report_lines.append(f"      offending agent: {agent}")
        report_lines.append(
            "Resolve by assigning a fresh working branch to all but one "
            "agent in each group (see docs/memory/feature-flows/ "
            "github-sync.md), then re-run the migration."
        )
        message = "\n".join(report_lines)
        # Print so the operator sees it even if logging is suppressed.
        print(message)
        logger.error(message)
        raise RuntimeError(message)

    cursor.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_git_config_repo_branch_unique "
        "ON agent_git_config(github_repo, working_branch) WHERE source_mode = 0"
    )
    conn.commit()
    print("Created S7 partial UNIQUE index idx_git_config_repo_branch_unique "
          "on agent_git_config(github_repo, working_branch) WHERE source_mode = 0")


def _migrate_agent_schedules_webhook(cursor, conn):
    """Add webhook_token and webhook_enabled columns to agent_schedules (WEBHOOK-001, #291)."""
    _safe_add_column(
        cursor, "agent_schedules", "webhook_token",
        "ALTER TABLE agent_schedules ADD COLUMN webhook_token TEXT",
    )
    _safe_add_column(
        cursor, "agent_schedules", "webhook_enabled",
        "ALTER TABLE agent_schedules ADD COLUMN webhook_enabled INTEGER DEFAULT 0",
    )

    # Partial unique index — only applies to rows where a token is set
    cursor.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_schedules_webhook_token "
        "ON agent_schedules(webhook_token) WHERE webhook_token IS NOT NULL"
    )
    conn.commit()


def _migrate_agent_schedules_webhook_auth(cursor, conn):
    """Add optional HMAC signature auth to schedule webhooks (trinity-enterprise#77).

    webhook_secret_encrypted holds an AES-256-GCM envelope of the signing secret
    (Invariant #12); webhook_auth_enabled gates verification in the public
    trigger. Both default off, so an existing token-in-URL webhook is unchanged.
    """
    _safe_add_column(
        cursor, "agent_schedules", "webhook_secret_encrypted",
        "ALTER TABLE agent_schedules ADD COLUMN webhook_secret_encrypted TEXT",
        log_msg="Adding webhook_secret_encrypted to agent_schedules for webhook signature auth (ent#77)...",
    )
    _safe_add_column(
        cursor, "agent_schedules", "webhook_auth_enabled",
        "ALTER TABLE agent_schedules ADD COLUMN webhook_auth_enabled INTEGER DEFAULT 0",
    )
    conn.commit()


def _migrate_agent_shared_files(cursor, conn):
    """Create agent_shared_files table and add file_sharing_enabled to agent_ownership.

    FILES-001 / amazing-file-outbound: outbound file sharing via public URL that
    inherits the agent's channel-access policy. Agents call the `share_file` MCP
    tool; backend extracts the named file via Docker SDK `get_archive` and mints
    a token-scoped download URL under /api/files/{id}.

    FK uses ON UPDATE CASCADE so rows self-heal if an agent is renamed
    (defense-in-depth alongside the explicit UPDATE in
    db.agent_settings.metadata.rename_agent).
    """
    cursor.execute("""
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
            FOREIGN KEY (agent_name) REFERENCES agent_ownership(agent_name)
                ON DELETE CASCADE ON UPDATE CASCADE
        )
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_files_agent ON agent_shared_files(agent_name)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_files_token ON agent_shared_files(download_token)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_files_expires ON agent_shared_files(expires_at) WHERE revoked_at IS NULL"
    )

    cursor.execute("PRAGMA table_info(agent_ownership)")
    columns = {row[1] for row in cursor.fetchall()}
    if "file_sharing_enabled" not in columns:
        cursor.execute(
            "ALTER TABLE agent_ownership ADD COLUMN file_sharing_enabled INTEGER DEFAULT 0"
        )

    conn.commit()


def _migrate_agent_sessions_tables(cursor, conn):
    """Create agent_sessions + agent_session_messages tables (Session tab).

    The Session tab is a parallel surface to Chat that uses
    ``claude --print --resume <uuid>`` to preserve tool memory and reasoning
    state across turns. Each ``agent_sessions`` row owns one Claude Code
    JSONL via ``cached_claude_session_id``. See
    ``docs/planning/SESSION_TAB_2026-04.md``.

    Schema lives independently from ``chat_sessions`` / ``chat_messages``;
    no foreign keys or shared columns. Cleanup on session delete cascades
    to messages.
    """
    cursor.execute("""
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
            FOREIGN KEY (user_id) REFERENCES users(id)
        )
    """)
    cursor.execute("""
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
            FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE CASCADE,
            FOREIGN KEY (user_id) REFERENCES users(id)
        )
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_sessions_agent_user "
        "ON agent_sessions(agent_name, user_id)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_sessions_status "
        "ON agent_sessions(status)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_session_messages_session "
        "ON agent_session_messages(session_id)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_session_messages_user "
        "ON agent_session_messages(user_id)"
    )
    conn.commit()


def _migrate_session_compact_events(cursor, conn):
    """Add compact-event observability columns (auto-compact surfacing).

    Claude Code's auto-compact (~85% of the model window) silently summarizes
    ~170k of conversation into a ~10k summary mid-turn. The events appear in
    the stream-json output as ``{"type":"system","subtype":"compact_boundary"}``.
    Capturing them gives users honest signal about what happened to a long-
    running session beyond the silent latency cost.

    Three additive, nullable columns:
      - ``agent_session_messages.compact_metadata`` — JSON list of events that
        fired during the turn that produced this assistant message.
      - ``agent_sessions.compact_count`` — running tally for fast reads;
        drives the inline reset hint without scanning per-message rows.
      - ``schedule_executions.compact_metadata`` — same JSON, denormalized so
        TasksPanel can render the badge without joining session messages.
    """
    _safe_add_column(
        cursor,
        "agent_session_messages",
        "compact_metadata",
        "ALTER TABLE agent_session_messages ADD COLUMN compact_metadata TEXT",
        log_msg="Adding compact_metadata column to agent_session_messages...",
    )
    _safe_add_column(
        cursor,
        "agent_sessions",
        "compact_count",
        "ALTER TABLE agent_sessions ADD COLUMN compact_count INTEGER DEFAULT 0",
        log_msg="Adding compact_count column to agent_sessions...",
    )
    _safe_add_column(
        cursor,
        "schedule_executions",
        "compact_metadata",
        "ALTER TABLE schedule_executions ADD COLUMN compact_metadata TEXT",
        log_msg="Adding compact_metadata column to schedule_executions...",
    )
    conn.commit()


def _migrate_public_links_type(cursor, conn):
    """Add type column to agent_public_links for SITE-001.

    'chat' is the legacy default; 'site' is the new type for live web-server proxying.
    """
    cursor.execute("PRAGMA table_info(agent_public_links)")
    columns = {row[1] for row in cursor.fetchall()}
    if "type" not in columns:
        cursor.execute(
            "ALTER TABLE agent_public_links ADD COLUMN type TEXT NOT NULL DEFAULT 'chat'"
        )
    conn.commit()


def _migrate_slack_bot_token_encryption(cursor, conn):
    """Encrypt plaintext Slack bot tokens at rest (#453).

    Walks `slack_link_connections.slack_bot_token` and `slack_workspaces.bot_token`
    once. For each row whose value starts with `xoxb-` (real Slack bot tokens
    always do), re-encrypt in place via `CredentialEncryptionService` (AES-256-GCM,
    JSON envelope) — same primitive Telegram and WhatsApp bindings already use.

    Idempotent at row level: rows that are already JSON envelopes are skipped.
    Idempotent at migration level: the runner tracks applied migrations in
    `schema_migrations` and won't re-run this on subsequent restarts.

    Hard-fail on missing CREDENTIAL_ENCRYPTION_KEY: matches the pattern already
    used by subscription_credentials, nevermined_agent_config, and the channel
    encryption helpers in db/{telegram,whatsapp,slack}_channels.py. The key MUST
    be set before this migration runs; otherwise the backend won't start.

    Background context: `slack_workspaces.bot_token` was rolled out with lazy
    encryption (encrypt-on-write + plaintext-fallback-on-read at
    `slack_channels.py:47-49`). That left two sources of plaintext on disk:
    rows written before the encryption rollout, and rows copied from the
    legacy `slack_link_connections` table by `_migrate_slack_channel_agents`.
    This one-shot pass closes both gaps. See project memory
    `project_453_slack_encryption.md` for full background.
    """
    from services.credential_encryption import CredentialEncryptionService
    encryption = CredentialEncryptionService()  # raises ValueError if key unset

    def _encrypt_table(table_name: str, token_column: str) -> tuple[int, int]:
        """Returns (encrypted_count, skipped_count). Skips rows that already
        look like JSON envelopes (the xoxb-* prefix is the only signal we
        trust for "this is plaintext that needs encrypting").
        """
        # Defensive: skip if the table doesn't exist on this DB
        cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        )
        if not cursor.fetchone():
            logger.info(f"#453 migration: table {table_name} not present, skipping")
            return (0, 0)

        cursor.execute(f"SELECT id, {token_column} FROM {table_name}")
        rows = cursor.fetchall()
        encrypted, skipped = 0, 0
        for row_id, value in rows:
            if not value or not value.startswith("xoxb-"):
                # Already encrypted (JSON envelope) or NULL — leave alone
                skipped += 1
                continue
            envelope = encryption.encrypt({"bot_token": value})
            cursor.execute(
                f"UPDATE {table_name} SET {token_column} = ? WHERE id = ?",
                (envelope, row_id),
            )
            encrypted += 1
        return (encrypted, skipped)

    link_enc, link_skip = _encrypt_table("slack_link_connections", "slack_bot_token")
    ws_enc, ws_skip = _encrypt_table("slack_workspaces", "bot_token")

    if link_enc or ws_enc:
        logger.info(
            f"#453 migration: encrypted {link_enc} slack_link_connections rows + "
            f"{ws_enc} slack_workspaces rows (skipped {link_skip + ws_skip} already-encrypted)"
        )
    else:
        logger.info(
            f"#453 migration: nothing to encrypt — all {link_skip + ws_skip} rows "
            f"already encrypted (or empty tables)"
        )
    conn.commit()


def _migrate_canary_violations_table(cursor, conn):
    """Create canary_violations table + indexes (CANARY-001 / Issue #411 — Phase 1).

    Stores orchestration-invariant violations recorded by the continuous
    canary harness. Schema is also defined in db/schema.py for fresh
    installs; this migration handles existing installs.
    """
    cursor.execute("PRAGMA table_info(canary_violations)")
    if cursor.fetchall():
        return  # already created (fresh-install path via init_schema)

    cursor.execute("""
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
    """)

    for ddl in [
        "CREATE INDEX IF NOT EXISTS idx_canary_violations_invariant "
        "ON canary_violations(invariant_id, snapshot_time DESC)",
        "CREATE INDEX IF NOT EXISTS idx_canary_violations_severity "
        "ON canary_violations(severity, snapshot_time DESC)",
        "CREATE INDEX IF NOT EXISTS idx_canary_violations_snapshot "
        "ON canary_violations(snapshot_time DESC)",
    ]:
        cursor.execute(ddl)

    conn.commit()
    print("Created canary_violations table with indexes (CANARY-001)")


def _migrate_execution_retry_count(cursor, conn):
    """Issue #678: track auto-retry attempts on schedule_executions.

    Backend's HTTPError handler detects the reader-race signature and
    retries once with the same execution_id (cap at 1). The column lets
    operators distinguish first-attempt failures from auto-retry outcomes
    and is surfaced through the `get_execution_result` MCP tool so callers
    can see when an implicit retry fired.
    """
    _safe_add_column(
        cursor,
        "schedule_executions",
        "retry_count",
        "ALTER TABLE schedule_executions ADD COLUMN retry_count INTEGER DEFAULT 0",
        log_msg="Issue #678: adding retry_count to schedule_executions",
    )
    conn.commit()


def _migrate_execution_retention_index(cursor, conn):
    """Issue #772: partial index on schedule_executions(completed_at) for terminal rows.

    Drives the execution_log null sweep and the row-delete sweep in
    cleanup_service. Partial predicate matches the WHERE clause of both sweeps
    so the planner uses an index range scan rather than a table scan.
    Idempotent: CREATE INDEX IF NOT EXISTS.
    """
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_executions_completed_terminal "
        "ON schedule_executions(completed_at) "
        "WHERE status IN ('completed', 'failed', 'terminated')"
    )
    conn.commit()


def _migrate_fix_retention_index_status_values(cursor, conn):
    """Issue #862: fix idx_executions_completed_terminal to use correct status values.

    The original migration (_migrate_execution_retention_index, #772) created
    the partial index with status IN ('completed', 'failed', 'terminated'), but
    TaskExecutionStatus uses 'success', 'failed', 'cancelled', 'skipped'.
    Only 'failed' rows were ever in the index — 'success' rows (99%+) were
    silently excluded, causing the execution_log and row-delete sweeps to
    report 0 pruned rows on every cycle despite eligible rows accumulating.

    Fix: drop the wrong index and recreate with the correct status set.
    CREATE INDEX IF NOT EXISTS alone would be a no-op on existing installs
    because the index already exists (with wrong predicate).
    """
    cursor.execute("DROP INDEX IF EXISTS idx_executions_completed_terminal")
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_executions_completed_terminal "
        "ON schedule_executions(completed_at) "
        "WHERE status IN ('success', 'failed', 'cancelled', 'skipped')"
    )
    conn.commit()


def _migrate_null_legacy_schedule_timeouts(cursor, conn):
    """Issue #913: NULL out legacy default schedule timeouts so the
    per-agent value actually takes effect.

    Before #913, `agent_schedules.timeout_seconds` was always populated
    (DEFAULT 900, later rewritten to 3600 by
    `_migrate_default_execution_timeout_to_3600`). The scheduler passed
    that value directly to `/api/internal/execute-task`, which meant the
    backend's per-agent fallback at `task_execution_service.py:281` was
    dead code on the scheduler path — and `PUT /api/agents/{name}/timeout`
    was silently ineffective for scheduled runs.

    The fix at the code layer is to round-trip None through the scheduler
    so the backend's per-agent fallback fires. But existing rows still
    carry a concrete 900/3600 value that came from the platform default,
    not from an operator choice — so the canary harness keeps firing S-03
    (slot TTL below per-agent floor) and E-01 (terminal-state closure)
    until those rows are cleared.

    We null out only rows whose value matches one of the historical
    defaults (900, 3600). Operators who explicitly set a different value
    are untouched. Same fidelity tradeoff as
    `_migrate_default_execution_timeout_to_3600` — accepted there for
    #665, accepted here for #913.

    Idempotent: subsequent runs find no matching rows and no-op.
    """
    cursor.execute(
        "UPDATE agent_schedules SET timeout_seconds = NULL "
        "WHERE timeout_seconds IN (900, 3600)"
    )
    conn.commit()


def _migrate_default_execution_timeout_to_3600(cursor, conn):
    """Issue #665: bump default chat execution timeout from 15min → 60min.

    Rewrites any `agent_ownership.execution_timeout_seconds` row that
    is still at the old 900s default to the new 3600s. Rows where the
    operator explicitly set a different value (which is every value
    except 900) are untouched — the assumption is that 900 means
    "never customised; tracking the platform default."

    Risk: an operator who deliberately set 900 to keep the old window
    gets upgraded. Acceptable per the issue text; the per-agent
    timeout endpoint (PUT /api/agents/{name}/timeout) is the explicit
    override for that case.

    Idempotent: subsequent runs find nothing at 900 and no-op.
    """
    cursor.execute(
        "UPDATE agent_ownership SET execution_timeout_seconds = 3600 "
        "WHERE execution_timeout_seconds = 900"
    )
    # Per-schedule override column has its own DEFAULT 900 in the DDL.
    # Without this bump the watchdog's
    # COALESCE(s.timeout_seconds, ao.execution_timeout_seconds, 900)
    # would still pick up 900 from the schedule row before falling
    # through to the agent's 3600 — defeating the intent of #665 for
    # scheduled tasks.
    cursor.execute(
        "UPDATE agent_schedules SET timeout_seconds = 3600 "
        "WHERE timeout_seconds = 900"
    )
    conn.commit()


def _migrate_agent_schedules_soft_delete(cursor, conn):
    """Issue #834 Phase 1b: soft-delete column + partial index on agent_schedules.

    Mirrors Phase 1a's agent_ownership column. `DELETE /api/agents/{name}/
    schedules/{id}` becomes UPDATE deleted_at; the cleanup_service sweep
    hard-deletes rows past `schedule_soft_delete_retention_days`.

    Partial index narrows the retention-sweep scan to actually-deleted
    rows so it stays cheap as the schedule count grows.
    """
    _safe_add_column(
        cursor,
        "agent_schedules",
        "deleted_at",
        "ALTER TABLE agent_schedules ADD COLUMN deleted_at TEXT",
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_schedules_deleted_at "
        "ON agent_schedules(deleted_at) WHERE deleted_at IS NOT NULL"
    )
    conn.commit()


def _migrate_agent_ownership_soft_delete(cursor, conn):
    """Issue #834 Phase 1a: soft-delete column + partial index on agent_ownership.

    Adds `deleted_at TEXT` (NULL = live). The hard-delete path on
    `agent_ownership` becomes a soft-delete (UPDATE deleted_at = now);
    the retention sweep in cleanup_service hard-deletes rows whose
    deleted_at is older than the configured retention window (default
    180 days) and runs the #816 cascade_delete at that point to clean
    child tables.

    The partial index narrows the retention-sweep scan to
    actually-deleted rows so it stays cheap as the live agent count
    grows.
    """
    _safe_add_column(
        cursor,
        "agent_ownership",
        "deleted_at",
        "ALTER TABLE agent_ownership ADD COLUMN deleted_at TEXT",
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_ownership_deleted_at "
        "ON agent_ownership(deleted_at) WHERE deleted_at IS NOT NULL"
    )
    conn.commit()


def _migrate_idempotency_keys_table(cursor, conn):
    """Create idempotency_keys table + index (RELIABILITY-006 / Issue #525).

    Backs the Idempotency-Key contract at every execution trigger boundary.
    Schema is also defined in db/schema.py for fresh installs; this migration
    handles existing installs.
    """
    cursor.execute("PRAGMA table_info(idempotency_keys)")
    if cursor.fetchall():
        return  # already created (fresh-install path via init_schema)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS idempotency_keys (
            scope TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            execution_id TEXT,
            status TEXT NOT NULL,
            response_snapshot TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (scope, idempotency_key)
        )
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_idempotency_created "
        "ON idempotency_keys(created_at)"
    )
    conn.commit()
    print("Created idempotency_keys table with index (RELIABILITY-006, #525)")


def _migrate_agent_loops_tables(cursor, conn):
    """Create agent_loops + agent_loop_runs tables and link to schedule_executions (#740).

    Adds the two new tables for sequential bounded task execution and a
    `loop_id` column on `schedule_executions` so each iteration's
    execution row joins back to its parent loop (timeline tagging).
    """
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS agent_loops (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            message_template TEXT NOT NULL,
            max_runs INTEGER NOT NULL,
            stop_signal TEXT,
            delay_seconds INTEGER NOT NULL DEFAULT 0,
            timeout_per_run INTEGER,
            model TEXT,
            allowed_tools TEXT,
            status TEXT NOT NULL,
            runs_completed INTEGER NOT NULL DEFAULT 0,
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
            completed_at TEXT
        )
    """)
    cursor.execute("""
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
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_loops_agent ON agent_loops(agent_name)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_loops_status ON agent_loops(status)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_loops_user ON agent_loops(started_by_user_id)")
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_loop_runs_loop ON agent_loop_runs(loop_id, run_number)"
    )
    _safe_add_column(
        cursor,
        "schedule_executions",
        "loop_id",
        "ALTER TABLE schedule_executions ADD COLUMN loop_id TEXT",
        log_msg="Adding loop_id column to schedule_executions for #740 loop linkage...",
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_executions_loop "
        "ON schedule_executions(loop_id) WHERE loop_id IS NOT NULL"
    )
    conn.commit()


def _migrate_agent_evaluations_table(cursor, conn):
    """Create the agent_evaluations table + indexes (ent#206).

    The behavioral-eval referee surface: a run's completion (clean-exit mirror)
    and its separate quality score, written ONLY by the platform/evaluator, never
    by the graded agent's key. Also defined in db/schema.py for fresh installs;
    this handles existing installs. Idempotent. Mirrored by Alembic
    0033_agent_evaluations for PostgreSQL (#1183 dual-track).
    """
    cursor.execute("PRAGMA table_info(agent_evaluations)")
    if cursor.fetchall():
        return
    cursor.execute("""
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
            FOREIGN KEY (execution_id) REFERENCES schedule_executions(id)
        )
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_evaluations_agent "
        "ON agent_evaluations(agent_name, created_at DESC)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_evaluations_execution "
        "ON agent_evaluations(execution_id)"
    )


def _migrate_subscription_headroom_history_table(cursor, conn):
    """Create the subscription_headroom_history table + indexes (ent#433).

    One row per #471 headroom probe, so utilization trends survive the single
    last-known-good Redis snapshot that overwrites itself on every probe. Also
    defined in db/schema.py for fresh installs; this handles existing installs.
    Idempotent. Mirrored by Alembic 0043_subscription_headroom_history for
    PostgreSQL (#1183 dual-track).

    The FOREIGN KEY is documentation only — `PRAGMA foreign_keys` is off
    platform-wide and the PG DDL path strips FK clauses outright, so the
    cascade is performed explicitly in `delete_subscription`.
    """
    cursor.execute("PRAGMA table_info(subscription_headroom_history)")
    if cursor.fetchall():
        return
    cursor.execute("""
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
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_headroom_history_sub_fetched "
        "ON subscription_headroom_history(subscription_id, fetched_at DESC)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_headroom_history_fetched "
        "ON subscription_headroom_history(fetched_at)"
    )


def _migrate_agent_reminders_table(cursor, conn):
    """Create the agent_reminders table + indexes (#1296).

    Durable one-shot deferred self-trigger: an agent schedules a future
    re-invocation of itself. The standalone scheduler arms a DateTrigger per
    pending row and, on fire, dispatches a normal execution of the same agent
    (``triggered_by="reminder"``). Mirrored by Alembic 0028_agent_reminders and
    the DDL in ``db/schema.py`` / MetaData in ``db/tables.py``. Kept
    byte-consistent across all four.
    """
    cursor.execute("""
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
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_reminders_agent "
        "ON agent_reminders(agent_name)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_reminders_active "
        "ON agent_reminders(fire_at) WHERE status IN ('pending', 'firing')"
    )
    conn.commit()


def _migrate_skill_sources_table(cursor, conn):
    """Create skill_sources + add agent_skills.source_id (ent#237).

    Multi-source skills library: one row per git repo the platform syncs
    skills from, replacing the single `skills_library_url` system setting.
    Mirrored by Alembic 0034_skill_sources and the DDL in `db/schema.py` /
    MetaData in `db/tables.py`. Kept consistent across all four.

    The pre-existing `skills_library_url` row is NOT read here — adopting it
    as a source is a filesystem operation too (the legacy clone at
    /data/skills-library/ has to move into a per-source subdir), so it lives
    in `skill_service` where both halves can succeed or fail together. A
    migration that moved only the DB half would leave the clone orphaned.
    """
    cursor.execute("""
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
            UNIQUE(url, ref)
        )
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_skill_sources_resolution "
        "ON skill_sources(priority, created_at) WHERE enabled = 1"
    )
    cursor.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_skill_sources_one_default "
        "ON skill_sources(is_default) WHERE is_default = 1"
    )
    # Nullable with no default: NULL means "assigned before multi-source, or
    # the source row was removed" and resolves by precedence like any other
    # bare name. Backfilling it would be a guess.
    _safe_add_column(
        cursor, "agent_skills", "source_id",
        "ALTER TABLE agent_skills ADD COLUMN source_id TEXT",
    )
    conn.commit()


def _migrate_agent_loops_failure_policy(cursor, conn):
    """Add per-loop failure-policy columns to agent_loops (#1167).

    `on_failure` ('abort'|'continue', default 'abort' = current fail-fast
    behavior), `max_consecutive_failures` (bounds continue mode), and a
    `failed_runs` counter for the terminal summary.
    """
    _safe_add_column(
        cursor, "agent_loops", "on_failure",
        "ALTER TABLE agent_loops ADD COLUMN on_failure TEXT NOT NULL DEFAULT 'abort'",
    )
    _safe_add_column(
        cursor, "agent_loops", "max_consecutive_failures",
        "ALTER TABLE agent_loops ADD COLUMN max_consecutive_failures INTEGER NOT NULL DEFAULT 3",
    )
    _safe_add_column(
        cursor, "agent_loops", "failed_runs",
        "ALTER TABLE agent_loops ADD COLUMN failed_runs INTEGER NOT NULL DEFAULT 0",
    )
    conn.commit()


def _migrate_users_suspended_at(cursor, conn):
    """#995 — user deactivation primitive.

    Adds `suspended_at TEXT` (NULL = active) to `users`. The OSS auth path
    (`get_current_user`) rejects any user whose `suspended_at` is set, so
    setting it blocks new logins AND invalidates live tokens on the next
    request. Edition-agnostic primitive: only the enterprise
    user-management module exposes a way to set/clear it (core-primitive +
    enterprise-knob, same pattern as #834).
    """
    _safe_add_column(
        cursor,
        "users",
        "suspended_at",
        "ALTER TABLE users ADD COLUMN suspended_at TEXT",
    )
    conn.commit()


def _migrate_activities_created_index(cursor, conn):
    """Issue #1265: standalone index on agent_activities(created_at DESC).

    The cross-agent timeline (/api/activities/timeline) sorts by created_at DESC
    with no agent_name predicate, which the composite idx_activities_agent
    (agent_name, created_at DESC) cannot serve as a sort — it degraded to a
    full scan + sort as activity volume grew with fleet size. Idempotent.
    """
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_activities_created "
        "ON agent_activities(created_at DESC)"
    )
    conn.commit()


def _migrate_operator_queue_cleared_at(cursor, conn):
    """#1017 — Clear All on the Operations Resolved tab.

    Adds `cleared_at TEXT` (NULL = visible) to `operator_queue`. Clearing
    the Resolved tab hides rows rather than deleting them: a DELETE would
    let the 5s sync loop resurrect any item whose agent-file entry still
    says 'pending' (always true for expired items, and for cancelled items
    whose status flip hasn't been written back yet). Actual deletion is the
    retention sweep's job (#1142).
    """
    _safe_add_column(
        cursor,
        "operator_queue",
        "cleared_at",
        "ALTER TABLE operator_queue ADD COLUMN cleared_at TEXT",
    )
    conn.commit()


def _migrate_operator_queue_request_id(cursor, conn):
    """#1631 — split the operator_queue `id`'s two jobs.

    `id` was populated with an AGENT-AUTHORED correlation string from the
    agent's ~/.trinity/operator-queue.json, but it is ALSO the fleet-wide
    PRIMARY KEY. Two agents picking the same id → the second agent's item was
    silently never created (the id-only exists() guard short-circuited it).

    Split the jobs: `id` becomes a platform-minted uuid (global handle), and
    the agent's string moves to a new `request_id` column scoped UNIQUE per
    agent. Backfill existing rows with their own id (already unique fleet-wide,
    so it can't violate the new (agent_name, request_id) index) and keeps old
    rows addressable by request_id. Additive — no rebuild.

    Idempotent (the runner calls migrations twice from init_database, and a
    fresh install already has the column + index via db/schema.py) and tolerant
    of the pre-operator_queue "no such table" case, like the sibling migration.
    """
    try:
        added = _safe_add_column(
            cursor,
            "operator_queue",
            "request_id",
            "ALTER TABLE operator_queue ADD COLUMN request_id TEXT",
        )
    except sqlite3.OperationalError as e:
        if "no such table" in str(e).lower():
            return  # table not created yet (migration ordering on a bare DB)
        raise
    # Backfill only unbackfilled rows so a re-run is a no-op.
    cursor.execute(
        "UPDATE operator_queue SET request_id = id WHERE request_id IS NULL"
    )
    cursor.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_operator_queue_agent_request "
        "ON operator_queue(agent_name, request_id)"
    )
    conn.commit()


def _migrate_agent_compatibility_results_table(cursor, conn):
    """Create agent_compatibility_results table (#668).

    Latest-snapshot-per-agent compatibility report (one row, upserted by
    agent_name). Schema is also defined in db/schema.py for fresh installs;
    this migration handles existing installs. Idempotent.
    """
    cursor.execute("PRAGMA table_info(agent_compatibility_results)")
    if cursor.fetchall():
        return  # already created (fresh-install path via init_schema)

    cursor.execute("""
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
    """)
    conn.commit()
    print("Created agent_compatibility_results table (#668)")


def _migrate_agent_loops_max_duration(cursor, conn):
    """#1156 — loop-level wall-clock deadline.

    Adds `max_duration_seconds INTEGER` (NULL = no deadline) to `agent_loops`.
    The runner stops the loop at the next iteration boundary once the deadline
    measured from `started_at` is exceeded (stop_reason='deadline_exceeded'),
    bounding total loop duration alongside the existing `max_runs` cap.
    """
    _safe_add_column(
        cursor,
        "agent_loops",
        "max_duration_seconds",
        "ALTER TABLE agent_loops ADD COLUMN max_duration_seconds INTEGER",
    )
    conn.commit()


def _migrate_agent_loops_max_cost(cursor, conn):
    """#1155 — per-loop USD cost budget.

    Adds `max_cost_usd REAL` (NULL = no limit) to `agent_loops`. The runner
    accumulates per-run cost and stops the loop at the next iteration boundary
    once accumulated cost meets/exceeds the budget
    (stop_reason='budget_exhausted'), bounding total loop spend alongside the
    existing `max_runs` cap. Mirrored by the Alembic revision
    0008_agent_loops_max_cost for PostgreSQL.
    """
    _safe_add_column(
        cursor,
        "agent_loops",
        "max_cost_usd",
        "ALTER TABLE agent_loops ADD COLUMN max_cost_usd REAL",
    )
    conn.commit()


def _migrate_execution_fan_out_task_id(cursor, conn):
    """#2524 — the caller's subtask id, on the row.

    `FanOutService` used to hold the batch in one coroutine and key its results
    by the caller's task id in a local dict. The aggregate is a query over
    `fan_out_id` now — that is what lets a fan-out run on the durable queue and
    what lets a status endpoint answer after the dispatching request is gone —
    so the id has to be persisted next to the execution it belongs to.

    Also adds a composite index: the join counts non-terminal rows for one
    `fan_out_id` on every fan-out terminal, which the existing single-column
    `idx_executions_fan_out` cannot serve without reading every row of the batch.

    Mirrored by the Alembic revision 0062_execution_fan_out_task_id.
    """
    _safe_add_column(
        cursor,
        "schedule_executions",
        "fan_out_task_id",
        "ALTER TABLE schedule_executions ADD COLUMN fan_out_task_id TEXT",
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_executions_fan_out_status "
        "ON schedule_executions(fan_out_id, status)"
    )
    conn.commit()


def _migrate_agent_loops_terminal_driven(cursor, conn):
    """#2523 — the two columns that let a loop live without an in-process runner.

    `LoopService._run` used to hold the whole loop in one `asyncio.Task`: a
    `for` loop over iterations, with the stop flag on an in-memory `_LoopHandle`
    and the inter-run pause as `asyncio.sleep`. Neither survives a restart, so
    startup recovery flipped every in-flight loop to `interrupted`. The loop is
    now driven by execution terminals instead, which needs those two pieces of
    state on the row:

      * `next_run_at`       — when the next iteration is due (the `delay_seconds`
                              pause). NULL means "not waiting"; a due-loop sweep
                              dispatches rows whose time has come.
      * `stop_requested_at` — replaces `_LoopHandle.should_stop`, so `stop_loop`
                              works on a loop this process never started.

    Everything else the runner kept locally was already persisted
    (`last_response`, `runs_completed`, `failed_runs`) or is derivable from
    `agent_loop_runs` (accumulated cost, consecutive failures, the #1157
    no-progress fingerprints), which is why only two columns are needed.

    Mirrored by the Alembic revision 0051_agent_loops_terminal_driven.
    """
    _safe_add_column(
        cursor,
        "agent_loops",
        "next_run_at",
        "ALTER TABLE agent_loops ADD COLUMN next_run_at TEXT",
    )
    _safe_add_column(
        cursor,
        "agent_loops",
        "stop_requested_at",
        "ALTER TABLE agent_loops ADD COLUMN stop_requested_at TEXT",
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_loops_next_run ON agent_loops(next_run_at)"
    )
    # Every execution terminal asks "is this a loop run?" — an indexed point
    # read, not a scan of every loop run ever recorded.
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_loop_runs_execution "
        "ON agent_loop_runs(execution_id)"
    )
    conn.commit()


def _migrate_agent_ownership_mcp_exposed(cursor, conn):
    """#846 — per-agent MCP exposure toggle.

    Adds ``mcp_exposed INTEGER DEFAULT 0`` to ``agent_ownership``. When set, the
    Trinity MCP server (which polls the backend) dynamically registers a
    dedicated ``chat_with_<slug>`` tool for the agent. Default 0 (OFF) — opt-in,
    owner-toggled. Mirrored by the Alembic revision
    0009_agent_ownership_mcp_exposed for PostgreSQL.
    """
    _safe_add_column(
        cursor,
        "agent_ownership",
        "mcp_exposed",
        "ALTER TABLE agent_ownership ADD COLUMN mcp_exposed INTEGER DEFAULT 0",
    )
    conn.commit()


def _migrate_rate_limit_events_failure_kind(cursor, conn):
    """#471 — split 429s from auth-class failures in the subscription failure stream.

    Adds ``failure_kind TEXT`` (nullable) to ``subscription_rate_limit_events``.
    The writer (``handle_subscription_failure``) has carried a ``failure_kind``
    param ("rate_limit" | "auth") since #441/#792 but never persisted it, so
    the table conflated broken-token auth failures with genuine quota 429s —
    and five downstream consumers (#471 badges, ent#259 tile, ent#351,
    ent#98/#101, ent#166) read this stream believing "count = 429s". NULL =
    pre-#471 row (kind unknown; the 24h sweep retires these within a day).
    Mirrored by Alembic revision 0040_rl_events_failure_kind for PostgreSQL.
    """
    _safe_add_column(
        cursor,
        "subscription_rate_limit_events",
        "failure_kind",
        "ALTER TABLE subscription_rate_limit_events ADD COLUMN failure_kind TEXT",
    )
    conn.commit()


def _migrate_agent_ownership_a2a_exposed(cursor, conn):
    """ent#157 — per-agent A2A inbound-server exposure toggle.

    Adds ``a2a_exposed INTEGER DEFAULT 0`` to ``agent_ownership``. When set, the
    public A2A surface (``GET /a2a/{name}/.well-known/agent-card.json`` + the
    JSON-RPC task endpoint) serves/accepts the agent; default 0 (OFF, safe by
    default). Edition-agnostic OSS primitive (the OSS routes read + enforce it);
    the WRITE is entitlement-gated by the enterprise A2A module (like
    ``mcp_exposed`` reads OSS but ``suspended_at`` is set only by enterprise).
    Mirrored by the Alembic revision 0035_agent_ownership_a2a_exposed for
    PostgreSQL (re-chained onto dev's head 0028_agent_reminders, #157).
    """
    _safe_add_column(
        cursor,
        "agent_ownership",
        "a2a_exposed",
        "ALTER TABLE agent_ownership ADD COLUMN a2a_exposed INTEGER DEFAULT 0",
    )
    conn.commit()



def _migrate_a2a_internal_scope(cursor, conn):
    """trinity-enterprise#838 — A2A exposure scope and the keyless trusted caller.

    ``agent_ownership.a2a_scope`` (``public`` | ``internal``, default
    ``public`` — today's behaviour) and ``a2a_keyless_internal`` (default 1:
    an internal-scope agent answers a trusted-network caller with no key), plus
    ``schedule_executions.source_host``, the address a keyless trusted caller's
    run is attributed to. Edition-agnostic OSS primitives the A2A server reads;
    the scope WRITE is the entitled enterprise setter, like ``a2a_exposed``.
    Mirrored by the Alembic revision 0096_a2a_internal_scope.
    """
    _safe_add_column(
        cursor, "agent_ownership", "a2a_scope",
        "ALTER TABLE agent_ownership ADD COLUMN a2a_scope TEXT DEFAULT 'public'",
    )
    _safe_add_column(
        cursor, "agent_ownership", "a2a_keyless_internal",
        "ALTER TABLE agent_ownership ADD COLUMN a2a_keyless_internal INTEGER DEFAULT 1",
    )
    _safe_add_column(
        cursor, "schedule_executions", "source_host",
        "ALTER TABLE schedule_executions ADD COLUMN source_host TEXT",
    )
    conn.commit()


def _migrate_agent_ownership_operator_resume(cursor, conn):
    """ent#329 — owner opt-in: an operator answer re-triggers the agent.

    Adds ``operator_resume_enabled INTEGER DEFAULT 0`` to ``agent_ownership``.
    An operator response is written back to the agent's queue file within ~5s but
    is only *processed* at the agent's next turn, so an agent with no schedule
    never acts on it — an approved action silently never runs. With this flag on,
    a CAS-won respond dispatches one execution carrying the item + answer.

    Default 0 and per-AGENT rather than per-request on purpose: a dispatch spends
    money, so it is never unconditional (respond-storms must not fan out
    executions), and an agent-declared per-request flag would let any agent turn
    any answer into spend — including a Workspace client's (ent#430 AC #3).

    Edition-agnostic OSS primitive: OSS owns the column, the dispatch and its
    enforcement; the entitled Workspace surface only renders the ask (the #995
    primitive/knob split). Mirrored by Alembic revision
    0039_agent_ownership_operator_resume for PostgreSQL.
    """
    _safe_add_column(
        cursor,
        "agent_ownership",
        "operator_resume_enabled",
        "ALTER TABLE agent_ownership ADD COLUMN operator_resume_enabled INTEGER DEFAULT 0",
    )
    conn.commit()


def _migrate_operator_resume_default_on(cursor, conn):
    """Agents wake on an answered ask by default (abilityai/trinity-enterprise#1108), data only.

    ``agent_ownership.operator_resume_enabled`` becomes tri-state: NULL is the
    platform default — ON — 0 the owner's explicit OFF, 1 the owner's explicit
    ON. The ent#329 column was added ``DEFAULT 0``, so every row holds 0
    whether or not an owner ever touched it; the toggle is audited
    (``audit_log`` ``operator_resume_config``, ``details.enabled``), so the
    one explicit-OFF signal there is: an agent whose LATEST toggle said
    ``false`` keeps its 0, every other 0 moves to NULL and inherits the
    default. A DB with no ``audit_log`` yet has no signal, and every 0 moves.
    Runs once (tracked in ``schema_migrations``); an owner's later OFF is then
    the only writer of a 0. New rows pass NULL explicitly
    (``register_agent_owner``) because SQLite keeps the baked ``DEFAULT 0``.

    Mirrored by the Alembic revision 0116_operator_resume_default_on.
    """
    cursor.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='audit_log'"
    )
    if cursor.fetchone():
        cursor.execute(
            """
            UPDATE agent_ownership SET operator_resume_enabled = NULL
            WHERE operator_resume_enabled = 0
              AND agent_name NOT IN (
                  SELECT a.target_id FROM audit_log a
                  WHERE a.event_action = 'operator_resume_config'
                    AND a.target_type = 'agent'
                    AND a.details LIKE '%"enabled": false%'
                    AND a.timestamp = (
                        SELECT MAX(b.timestamp) FROM audit_log b
                        WHERE b.event_action = 'operator_resume_config'
                          AND b.target_type = 'agent'
                          AND b.target_id = a.target_id
                    )
              )
            """
        )
    else:
        cursor.execute(
            "UPDATE agent_ownership SET operator_resume_enabled = NULL"
            " WHERE operator_resume_enabled = 0"
        )
    conn.commit()


def _migrate_operator_queue_wake_state(cursor, conn):
    """abilityai/trinity-enterprise#1108 AC #4 — the answer wake's status on the ask.

    One nullable TEXT column on `operator_queue`: `wake_state`. NULL on a row
    that owes no wake (or predates the column), `pending` when the answer wake
    found the agent stopped or missing ("agent not yet woken" — its next start
    re-dispatches it once, `operator_resume_service.redispatch_pending_wakes`),
    `woken` once a turn carried the ending. No default, no backfill: a wake
    before this column either happened or was readable on the next turn
    through the Execution Context line, which now marks `woken` too.
    PostgreSQL twin: Alembic `0117_operator_queue_wake_state`.
    """
    _safe_add_column(
        cursor,
        "operator_queue",
        "wake_state",
        "ALTER TABLE operator_queue ADD COLUMN wake_state TEXT",
        log_msg="Adding wake_state to operator_queue for the deferred answer wake (abilityai/trinity-enterprise#1108)",
    )
    conn.commit()


def _migrate_agent_ownership_tts_voice(cursor, conn):
    """epic #24 / #25 — outbound voice replies (shared agent-level config).

    Adds ``tts_voice_replies_enabled INTEGER DEFAULT 0`` and ``tts_voice_id TEXT``
    to ``agent_ownership``. When enabled with a voice id, channel adapters speak
    the agent's reply via the shared ``services/tts_service.py`` (ElevenLabs →
    OGG/Opus). Shared per-agent primitive (no per-channel column sprawl) consumed
    by Telegram (#25) first, then Slack (#26) and WhatsApp (trinity-enterprise#56).
    Default OFF. Mirrored by Alembic 0011_agent_ownership_tts_voice for PostgreSQL.
    """
    _safe_add_column(
        cursor,
        "agent_ownership",
        "tts_voice_replies_enabled",
        "ALTER TABLE agent_ownership ADD COLUMN tts_voice_replies_enabled INTEGER DEFAULT 0",
    )
    _safe_add_column(
        cursor,
        "agent_ownership",
        "tts_voice_id",
        "ALTER TABLE agent_ownership ADD COLUMN tts_voice_id TEXT",
    )
    conn.commit()


def _migrate_agent_ownership_ephemeral(cursor, conn):
    """trinity-enterprise#69 — ephemeral "ghost" agents + spawn provenance.

    Adds the ephemeral-lifecycle columns to ``agent_ownership``:
    ``is_ephemeral INTEGER DEFAULT 0`` (1 = budgeted ghost, hard-discarded at
    budget), ``ephemeral_max_executions INTEGER`` (NULL = no exec budget),
    ``ephemeral_expires_at TEXT`` (ALWAYS stamped for ghosts — no immortal
    ghost; also the durable discard-intent marker), and the Part 2 spawn
    provenance ``spawned_by_agent TEXT`` + ``spawned_by_key_id TEXT`` (set for
    ANY agent-spawned creation, durable or ephemeral). All additive, nullable /
    default-0 — existing rows unaffected. Mirrored by Alembic
    0016_agent_ownership_ephemeral for PostgreSQL.
    """
    for col, ddl in (
        ("is_ephemeral", "ALTER TABLE agent_ownership ADD COLUMN is_ephemeral INTEGER DEFAULT 0"),
        ("ephemeral_max_executions", "ALTER TABLE agent_ownership ADD COLUMN ephemeral_max_executions INTEGER"),
        ("ephemeral_expires_at", "ALTER TABLE agent_ownership ADD COLUMN ephemeral_expires_at TEXT"),
        ("spawned_by_agent", "ALTER TABLE agent_ownership ADD COLUMN spawned_by_agent TEXT"),
        ("spawned_by_key_id", "ALTER TABLE agent_ownership ADD COLUMN spawned_by_key_id TEXT"),
    ):
        _safe_add_column(cursor, "agent_ownership", col, ddl)
    conn.commit()


def _migrate_agent_loops_no_progress(cursor, conn):
    """#1157 — no-progress / doom-loop detection.

    Adds `no_progress_threshold INTEGER` to `agent_loops`. NULL = disabled
    (back-compat for in-flight loops created before this change); new loops
    created via the API/MCP default to 3. The runner fingerprints each
    successful run's response and stops the loop (stop_reason='no_progress')
    once K consecutive runs produce an identical fingerprint.
    """
    _safe_add_column(
        cursor,
        "agent_loops",
        "no_progress_threshold",
        "ALTER TABLE agent_loops ADD COLUMN no_progress_threshold INTEGER",
    )
    conn.commit()


def _migrate_agent_reports_table(cursor, conn):
    """Create agent_reports table (#918).

    Agent-published structured reports (telemetry / domain reports) surfaced on
    the dashboard. Schema is also defined in db/schema.py for fresh installs;
    this migration handles existing installs. Idempotent. Mirrored by the
    Alembic revision 0006_agent_reports for PostgreSQL.
    """
    cursor.execute("PRAGMA table_info(agent_reports)")
    if cursor.fetchall():
        return  # already created (fresh-install path via init_schema)

    cursor.execute("""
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
            FOREIGN KEY (user_id) REFERENCES users(id)
        )
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_reports_agent "
        "ON agent_reports(agent_name, created_at DESC)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_reports_type "
        "ON agent_reports(report_type, created_at DESC)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_reports_created "
        "ON agent_reports(created_at)"
    )
    conn.commit()
    print("Created agent_reports table (#918)")


def _migrate_agent_ownership_tts_channel_flags(cursor, conn):
    """trinity-enterprise#117 — per-channel voice-allowed flags.

    Adds ``tts_voice_{telegram,slack,whatsapp}_enabled INTEGER DEFAULT 1`` to
    ``agent_ownership``. Voice enablement + voice selection stay agent-level
    (``tts_voice_replies_enabled`` / ``tts_voice_id``); these three flags let an
    owner allow/deny voice per channel. DEFAULT 1 so an already-enabled agent keeps
    the capability on every channel (the behavior change is always-voice →
    agent-chosen, not a loss of channel coverage). Mirrored by Alembic
    0017_agent_ownership_tts_channel_flags for PostgreSQL.
    """
    for channel in ("telegram", "slack", "whatsapp"):
        col = f"tts_voice_{channel}_enabled"
        _safe_add_column(
            cursor,
            "agent_ownership",
            col,
            f"ALTER TABLE agent_ownership ADD COLUMN {col} INTEGER DEFAULT 1",
        )
    conn.commit()


def _migrate_schedule_executions_source_channel(cursor, conn):
    """trinity-enterprise#117 — persist channel delivery target on the execution.

    Adds ``source_channel`` / ``source_channel_chat_id`` / ``source_channel_thread``
    (all nullable TEXT) to ``schedule_executions``. Populated by the channel message
    router so the ``send_voice_reply`` MCP tool (#117) can reconstruct the exact
    delivery destination from an ``execution_id`` alone — works for group chats and
    unverified users, with thread fidelity. NULL for non-channel executions.
    Mirrored by Alembic 0018_schedule_executions_source_channel for PostgreSQL.
    """
    for col in ("source_channel", "source_channel_chat_id", "source_channel_thread"):
        _safe_add_column(
            cursor,
            "schedule_executions",
            col,
            f"ALTER TABLE schedule_executions ADD COLUMN {col} TEXT",
        )


def _migrate_enterprise_connectors_table(cursor, conn):
    """Create enterprise_connectors table (per-agent MCP connector, ent#46 → OSS #118).

    Config row per agent: enabled + exposed-playbook allow-list. Schema is also in
    db/schema.py for fresh installs; this handles existing installs. Idempotent —
    ``CREATE TABLE IF NOT EXISTS`` on the SAME name the enterprise module used, so an
    existing enterprise install adopts its data unchanged (zero data migration, no
    duplicate-table drift, #118). Mirrored by Alembic 0015_enterprise_connectors for PG.
    """
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS enterprise_connectors (
            agent_name TEXT PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 0,
            exposed_playbooks TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.commit()


def _migrate_agent_sync_state_git_dir_bytes(cursor, conn):
    """Add git_dir_bytes to agent_sync_state (#1596).

    Records the agent's `.git` on-disk size (measured by the auto-sync heartbeat)
    so operators can watch workspace-repo bloat before the disk fills. Nullable —
    populated on the next sync of a git-enabled agent.
    """
    _safe_add_column(
        cursor,
        "agent_sync_state",
        "git_dir_bytes",
        "ALTER TABLE agent_sync_state ADD COLUMN git_dir_bytes INTEGER",
    )
    # #2800 widened this column to BIGINT on PostgreSQL (Alembic
    # `0063_agent_sync_state_git_dir_bytes_bigint`) and in `schema.py`. There is
    # deliberately NO SQLite migration for it: INTEGER and BIGINT are the same
    # 64-bit INTEGER affinity here, so an upgraded file declaring INTEGER and a
    # fresh one declaring BIGINT store identical values — and the schema-parity
    # suite cannot tell them apart anyway (both of its fixtures build from
    # empty, so `init_schema` creates this table in both snapshots). A
    # rename-swap rebuild of a live table at boot buys nothing on this track.

def _migrate_agent_sync_state_gc_signals(cursor, conn):
    """Add pack_count / loose_objects / maintenance_failures to agent_sync_state (#1595).

    Git-maintenance health signals measured by the auto-sync heartbeat
    (`git count-objects -v`): pack and loose-object counts drive the bloat
    observability the killed-auto-gc incident lacked, and the consecutive
    maintenance-failure counter lets SyncHealthService edge-trigger an
    operator alert. All nullable/default-0 — populated on the next sync of a
    git-enabled agent.
    """
    _safe_add_column(
        cursor,
        "agent_sync_state",
        "pack_count",
        "ALTER TABLE agent_sync_state ADD COLUMN pack_count INTEGER",
    )
    _safe_add_column(
        cursor,
        "agent_sync_state",
        "loose_objects",
        "ALTER TABLE agent_sync_state ADD COLUMN loose_objects INTEGER",
    )
    _safe_add_column(
        cursor,
        "agent_sync_state",
        "maintenance_failures",
        "ALTER TABLE agent_sync_state ADD COLUMN maintenance_failures INTEGER DEFAULT 0",
    )


def _migrate_agent_ownership_volume_base_name(cursor, conn):
    """#1664 — pin an agent's Docker data-volume identity to the ownership row.

    Adds ``volume_base_name TEXT`` (NULL ⇒ the volume base is ``agent_name``,
    the case for every agent that was never renamed). Rename keeps the agent's
    existing volumes (Docker can rename neither a volume nor its immutable
    ``trinity.agent-name`` label), so after a rename the volume's own identity
    is stale and the #1581 orphan sweep read it as a dead agent's leftovers.
    Freezing the volume base here makes ownership resolvable from the DB rather
    than from the volume's self-description. Backfill is a no-op by
    construction: NULL already means "same as agent_name", which is correct for
    every pre-existing row EXCEPT agents renamed before this migration — those
    are healed at boot by ``CleanupService._heal_renamed_volume_bases``
    (services/cleanup_service.py), which reads Docker's container mounts (the
    only surviving record of the old volume name). Mirrored by Alembic
    0024_agent_ownership_volume_base_name.
    """
    _safe_add_column(
        cursor,
        "agent_ownership",
        "volume_base_name",
        "ALTER TABLE agent_ownership ADD COLUMN volume_base_name TEXT",
    )
    conn.commit()


def _migrate_agent_ownership_display_label(cursor, conn):
    """ent#181 — the human-facing agent label.

    Adds ``display_label TEXT`` (nullable) to ``agent_ownership``. NULL means
    "render the slug", which is exactly today's behaviour, so no backfill and
    every existing agent looks unchanged until someone sets a label.

    The column is presentation only — the slug (``agent_name``) stays the
    identity every route, container, volume, MCP key and A2A card keys on.
    Mirrored by Alembic 0025_agent_ownership_display_label.
    """
    _safe_add_column(
        cursor,
        "agent_ownership",
        "display_label",
        "ALTER TABLE agent_ownership ADD COLUMN display_label TEXT",
    )
    conn.commit()


def _migrate_users_github_pat(cursor, conn):
    """ent#162 — per-user GitHub PAT.

    Adds ``github_pat_encrypted TEXT`` (NULL = no personal credential) to
    ``users``. A user configures one GitHub token in their own settings; agent
    creation then resolves per-agent → owner's per-user → global, so a non-admin
    is no longer confined to the admin PAT's repo scope. Stored as an
    AES-256-GCM envelope via ``CredentialEncryptionService`` (Invariant #12), the
    same shape as the per-agent PAT (``agent_git_config.github_pat_encrypted``).
    Backfill is a no-op: NULL means "no personal credential", correct for every
    existing user. Mirrored by Alembic 0027_users_github_pat.
    """
    _safe_add_column(
        cursor,
        "users",
        "github_pat_encrypted",
        "ALTER TABLE users ADD COLUMN github_pat_encrypted TEXT",
    )
    conn.commit()


def _migrate_schedule_executions_pull_claim_lease(cursor, conn):
    """#1081 Phase 0 — dark pull/work-stealing coordination columns.

    Adds three nullable, currently-unread columns to ``schedule_executions``:
    - ``claim_token`` (TEXT): opaque token a worker will stamp when it claims a
      queued execution (pull mode).
    - ``lease_expires_at`` (TEXT): ISO-8601 UTC lease deadline, matching the
      ``utc_now_iso()`` convention used elsewhere in this schema.
    - ``claimed_by_worker`` (TEXT): identity of the claiming worker.

    "Dark" = the columns exist but nothing reads or writes them yet. This is
    pure schema groundwork for the pull-coordination phases (umbrella #1081);
    no endpoint, service, or runtime behavior changes here. Mirrored by the
    Alembic revision 0020_schedule_executions_pull_claim_lease for PostgreSQL.
    """
    new_columns = [
        ("claim_token", "TEXT"),
        ("lease_expires_at", "TEXT"),
        ("claimed_by_worker", "TEXT"),
    ]
    for col_name, col_type in new_columns:
        _safe_add_column(
            cursor,
            "schedule_executions",
            col_name,
            f"ALTER TABLE schedule_executions ADD COLUMN {col_name} {col_type}",
            log_msg=f"Adding {col_name} column to schedule_executions for pull coordination (#1081)...",
        )
    conn.commit()


def _migrate_schedule_executions_redelivery_count(cursor, conn):
    """#1081 Phase 3 (#429 / #1402) — lease-reaper re-delivery counter.

    Adds ``redelivery_count`` (INTEGER, default 0) to ``schedule_executions``.
    A pull-claimed task whose worker dies leaves a ``running`` row with a past
    ``lease_expires_at``; the single lease-reaper re-queues the SAME row
    (preserving ``execution_id``) and bumps this counter. At
    ``MAX_REDELIVERY`` (default 3) the row is poison-parked to the operator
    queue instead of re-queued.

    DISTINCT from ``retry_count`` (#678 reader-race in-line retry) — that column
    is untouched. Mirrored by the Alembic revision
    ``0021_schedule_executions_redelivery_count`` for PostgreSQL.
    """
    _safe_add_column(
        cursor,
        "schedule_executions",
        "redelivery_count",
        "ALTER TABLE schedule_executions ADD COLUMN redelivery_count INTEGER DEFAULT 0",
        log_msg="Adding redelivery_count column to schedule_executions for the lease reaper (#429/#1402)...",
    )
    conn.commit()


def _migrate_product_events_table(cursor, conn):
    """Create product_events table (ent#184).

    Local product-event capture — activation funnel, Tier-1. Local-only,
    default-on, zero egress. Records onboarding-wizard step transitions; the
    first-value events are derived on read from audit_log/agent_activities.
    Schema is also in db/schema.py for fresh installs; this handles existing
    installs. Idempotent. Mirrored by the Alembic revision 0029_product_events
    for PostgreSQL.
    """
    cursor.execute("PRAGMA table_info(product_events)")
    if cursor.fetchall():
        return  # already created (fresh-install path via init_schema)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS product_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            installation_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            event_context TEXT,
            created_at TEXT NOT NULL
        )
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_product_events_type_created "
        "ON product_events(event_type, created_at)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_product_events_created "
        "ON product_events(created_at)"
    )
    conn.commit()
    print("Created product_events table (ent#184)")


def _migrate_slack_channel_allow_proactive(cursor, conn):
    """ent#223 — per-channel proactive consent for Slack.

    Adds ``allow_proactive INTEGER DEFAULT 0`` to ``slack_channel_agents``. In an
    open Slack workspace users never authenticate, so the per-recipient consent
    model (``agent_sharing.allow_proactive``, keyed by verified email) has nobody
    to key on; for Slack the consent unit is the CHANNEL BINDING.

    Default posture, and why it differs for existing vs new rows:
      * NEW bindings default to 0 (deny) — binding an agent to a channel is not
        by itself consent to unprompted posts; consent is explicit, matching the
        DM path.
      * EXISTING bindings are backfilled to 1 (allow) — channel posts had no
        consent gate at all before this migration, so leaving them at 0 would
        silently break every working integration. The AC is explicit that
        existing behavior must not silently flip.

    Mirrored by Alembic 0030_slack_channel_allow_proactive.
    """
    added = _safe_add_column(
        cursor,
        "slack_channel_agents",
        "allow_proactive",
        "ALTER TABLE slack_channel_agents ADD COLUMN allow_proactive INTEGER DEFAULT 0",
    )
    if added:
        # Preserve today's behavior for bindings that already exist.
        cursor.execute(
            "UPDATE slack_channel_agents SET allow_proactive = 1 "
            "WHERE allow_proactive IS NULL OR allow_proactive = 0"
        )


def _migrate_telegram_progress_indicator(cursor, conn):
    """ent#264 — per-binding toggle for the Telegram in-progress indicator.

    Adds ``progress_indicator_enabled INTEGER DEFAULT 1`` to
    ``telegram_bindings``. Default ON for EVERYONE (the AC), unlike ent#223's
    deny-for-new posture: no backfill UPDATE is needed because SQLite's
    ``ALTER TABLE ADD COLUMN ... DEFAULT 1`` physically populates existing
    rows with 1 (no NULLs arise from the migration itself). The Python-side
    ``v is None or v != 0`` read predicate is defense-in-depth for edge
    writes, not the backfill mechanism.

    Mirrored by Alembic 0032_telegram_progress_indicator.
    """
    _safe_add_column(
        cursor,
        "telegram_bindings",
        "progress_indicator_enabled",
        "ALTER TABLE telegram_bindings ADD COLUMN progress_indicator_enabled INTEGER DEFAULT 1",
    )


def _migrate_telegram_group_context(cursor, conn):
    """ent#600 — Telegram group conversation context.

    Three additive, nullable/defaulted columns:

    * ``telegram_bindings.can_read_all_group_messages INTEGER`` — Telegram's
      ``getMe`` fact (Privacy Mode off ⇒ 1). NULL = never checked; refreshed at
      connect, Verify, and when the bot is added to a group.
    * ``telegram_group_configs.last_untagged_seen_at TEXT`` — when an un-tagged
      message last reached the bot in that group: the per-group proof that it
      sees the conversation (an admin bot does regardless of Privacy Mode).
    * ``telegram_group_configs.context_enabled INTEGER DEFAULT 1`` — per-group
      opt-out. ``ADD COLUMN ... DEFAULT 1`` populates existing rows, so every
      current group gets context ON without a backfill UPDATE (ent#264's shape).

    Mirrored by Alembic 0079_telegram_group_context.
    """
    _safe_add_column(
        cursor,
        "telegram_bindings",
        "can_read_all_group_messages",
        "ALTER TABLE telegram_bindings ADD COLUMN can_read_all_group_messages INTEGER",
    )
    _safe_add_column(
        cursor,
        "telegram_group_configs",
        "last_untagged_seen_at",
        "ALTER TABLE telegram_group_configs ADD COLUMN last_untagged_seen_at TEXT",
    )
    _safe_add_column(
        cursor,
        "telegram_group_configs",
        "context_enabled",
        "ALTER TABLE telegram_group_configs ADD COLUMN context_enabled INTEGER DEFAULT 1",
    )


def _migrate_channel_report_back_columns(cursor, conn):
    """ent#265 — channel completion report-back: Telegram leg + binding identity.

    Two ADD COLUMNs in one entry (multi-table precedent: ``_migrate_access_control``):

    * ``schedule_executions.source_channel_agent`` (nullable TEXT) — "the agent
      whose channel binding owns this execution's inherited context". Written
      ONLY at the /task row-creation point when channel context is inherited
      from a parent execution (parent's own ``source_channel_agent``, else the
      parent's agent name — transitive across A→B→C). NULL for direct rows;
      the completion reporter falls back to the executing agent, which is
      byte-identical legacy behavior.
    * ``telegram_group_configs.allow_proactive INTEGER DEFAULT 1`` — per-group
      consent for completion reports (the Telegram analog of ent#223's Slack
      channel-binding flag). DEFAULT 1 fills existing rows on read AND covers
      new inserts, so no backfill UPDATE is needed. Allow is the deliberate
      default (unlike Slack's new-deny split): the reporter posts only into
      chats that initiated the work — the group-scale analog of DM
      consent-by-construction — and the toggle is an opt-out mute.

    Mirrored by Alembic 0031_channel_report_back for PostgreSQL.
    """
    _safe_add_column(
        cursor,
        "schedule_executions",
        "source_channel_agent",
        "ALTER TABLE schedule_executions ADD COLUMN source_channel_agent TEXT",
    )
    _safe_add_column(
        cursor,
        "telegram_group_configs",
        "allow_proactive",
        "ALTER TABLE telegram_group_configs ADD COLUMN allow_proactive INTEGER DEFAULT 1",
    )


def _migrate_client_portal_tables_to_oss(cursor, conn):
    """Adopt the Workspace / client-portal tables onto the OSS track (ent#356).

    The module moved from the entitled enterprise seam into OSS core, so its
    three tables move from `enterprise_schema_migrations` to `schema_migrations`.

    ADOPTION, NOT CREATION. On every existing entitled install these tables
    already exist — created by the enterprise runner — and carry live client
    conversations. The acceptance criteria for the move are explicit that there
    is no data migration and no re-auth for signed-in clients, so every
    statement here is IF NOT EXISTS and this migration is a NO-OP on those
    installs. It does real work only on a fresh or community build.

    The `enterprise_` table-name prefix is therefore load-bearing history, not a
    licensing claim: renaming would be exactly the data migration this forbids.

    Mirrored by Alembic `0036_client_portal_oss` and the DDL in `db/schema.py`.
    """
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS enterprise_portal_sessions (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            client_email TEXT NOT NULL,
            title TEXT,
            created_at TEXT NOT NULL,
            last_message_at TEXT,
            message_count INTEGER NOT NULL DEFAULT 0
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS enterprise_portal_messages (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            client_email TEXT NOT NULL,
            session_id TEXT,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            cost REAL,
            created_at TEXT NOT NULL
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS enterprise_client_blocks (
            email TEXT PRIMARY KEY,
            blocked_at TEXT NOT NULL,
            blocked_by_id TEXT,
            blocked_by_email TEXT,
            reason TEXT
        )
    """)
    # `session_id` predates this move on the enterprise track (its 0001
    # migration added it to an already-shipped messages table). A fresh OSS
    # build gets it from the CREATE above; an adopted install already has it.
    # Add defensively so a half-migrated enterprise install cannot land here
    # without the column the index below needs.
    cursor.execute("PRAGMA table_info(enterprise_portal_messages)")
    if "session_id" not in {row[1] for row in cursor.fetchall()}:
        cursor.execute("ALTER TABLE enterprise_portal_messages ADD COLUMN session_id TEXT")

    for index_sql in (
        "CREATE INDEX IF NOT EXISTS idx_portal_messages_convo "
        "ON enterprise_portal_messages(agent_name, client_email, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_portal_sessions_convo "
        "ON enterprise_portal_sessions(agent_name, client_email, last_message_at)",
        "CREATE INDEX IF NOT EXISTS idx_portal_messages_session "
        "ON enterprise_portal_messages(session_id, created_at)",
    ):
        cursor.execute(index_sql)
    conn.commit()


def _migrate_portal_session_resume(cursor, conn):
    """Give a Workspace thread the resume state a Session row already had (ent#358).

    The Workspace absorbs the Session surface, so it has to resume the way the
    Session did — `claude --print --resume <uuid>` against a cached id, not a
    replay of prior messages as prompt text. These are the three columns that
    make that possible, and they are the same three `agent_sessions` carries.

    Additive and defaulted: existing threads land with a NULL cache, so their
    next turn is a cold turn that writes a JSONL and caches its id. No thread
    loses history — history persistence is untouched.
    """
    cursor.execute("PRAGMA table_info(enterprise_portal_sessions)")
    existing = {row[1] for row in cursor.fetchall()}
    if not existing:
        # Table absent (client_portal tables migration has not run yet on this
        # DB) — its CREATE already carries these columns, so nothing to do.
        return
    for col_name, col_type in (
        ("cached_claude_session_id", "TEXT"),
        ("last_resume_at", "TEXT"),
        ("consecutive_resume_failures", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if col_name not in existing:
            cursor.execute(
                f"ALTER TABLE enterprise_portal_sessions ADD COLUMN {col_name} {col_type}"
            )
    conn.commit()


def _migrate_operator_queue_addressed_to(cursor, conn):
    """Address an operator-queue item to a specific human (ent#364).

    `agent_name` says WHICH AGENT an item belongs to; nothing said which person
    should answer it. Workspace asks need that, and it has to be a column rather
    than a key inside `context`: `context` is agent-authored free-form JSON, so
    burying the addressee there would let an agent decide who may answer and whose
    sidebar an ask appears in. The value is validated at the ingestion boundary
    (`operator_queue_service`) against the agent's roster.

    Nullable with no default, so every existing row keeps meaning exactly what it
    meant: an ask for the operator.
    """
    _safe_add_column(
        cursor,
        "operator_queue",
        "addressed_to_email",
        "ALTER TABLE operator_queue ADD COLUMN addressed_to_email TEXT",
        log_msg="Adding addressed_to_email to operator_queue for workspace asks (ent#364)",
    )
    conn.commit()


def _migrate_operator_queue_sync_state(cursor, conn):
    """#2915 — the operator-queue file sync tells the truth.

    Eight nullable columns record what the poller last established about the
    agent's file entry (`sync_state` / `sync_detail` / `sync_updated_at` /
    `last_confirmed_at`), whether the human's answer ever reached the agent
    (`delivery_state` / `delivery_detail` / `delivery_updated_at`) and whether the
    human answered a diverged item knowingly (`divergence_acknowledged_at`, which
    lets the write-back deliver into the entry as it is now). No default and
    no backfill on purpose: a NULL renders as "not yet checked" — the honest
    state for every row the loop has not looked at since this landed — never as
    confirmed. The row's own title/question/options/expires_at are the ingest
    snapshot the fingerprint compares against, so nothing else is stored.
    """
    for column in (
        "sync_state", "sync_detail", "sync_updated_at", "last_confirmed_at",
        "delivery_state", "delivery_detail", "delivery_updated_at",
        "divergence_acknowledged_at",
    ):
        _safe_add_column(
            cursor,
            "operator_queue",
            column,
            f"ALTER TABLE operator_queue ADD COLUMN {column} TEXT",
            log_msg=f"Adding {column} to operator_queue for sync honesty (#2915)",
        )
    conn.commit()


def _migrate_operator_queue_ask_object(cursor, conn):
    """trinity-enterprise#611 — the ask object: how an ask ended, and who raised it.

    Twelve nullable TEXT columns, one migration for everything #611 writes (two
    stacked revisions would double the re-parent risk, #2068).

    The endings ledger: `disposition` (answered | cancelled | expired),
    `disposed_at`, `disposed_by` (person | timeout), `disposed_by_email`,
    `disposition_reason` (the operator's optional cancel reason) and `batch_id`
    (one uuid per bulk-cancel sweep) — each written in the same compare-and-set
    UPDATE that flips `status`.

    The agent-raised ask: `raised_by` (agent | gate), `channel` (file | mcp),
    `to_role`, `resolved_to` (JSON list of person refs), `proposal` (JSON) and
    `supersedes_expired` (the predecessor row's uuid). Written only from
    keyword-only arguments, never from an agent's file entry.

    No default and no backfill: a row that ended before the ledger keeps a NULL
    disposition and reads from `status`, never from an invented ending time.
    """
    for column in (
        "disposition", "disposed_at", "disposed_by", "disposed_by_email",
        "disposition_reason", "batch_id",
        "raised_by", "channel", "to_role", "resolved_to", "proposal",
        "supersedes_expired",
    ):
        _safe_add_column(
            cursor,
            "operator_queue",
            column,
            f"ALTER TABLE operator_queue ADD COLUMN {column} TEXT",
            log_msg=f"Adding {column} to operator_queue for the ask object (trinity-enterprise#611)",
        )
    conn.commit()


def _migrate_operator_queue_replace(cursor, conn):
    """#3247 — an agent replaces one of its OWN pending asks.

    Two nullable TEXT link columns on `operator_queue`: `replaces` on the
    successor (the predecessor row's uuid) and `replaced_by` on the predecessor
    (the successor row's uuid). Both are stamped inside the one per-agent
    locked transaction that ends the predecessor (`cancelled` /
    `disposed_by='agent'` / `disposition_reason='replaced'`) and inserts the
    successor, so each row is self-describing: a surface that holds only one
    of the pair still knows the other.

    No default and no backfill; nothing indexes them (nothing queries by them).
    PostgreSQL twin: Alembic `0097_operator_queue_replace`.
    """
    for column in ("replaces", "replaced_by"):
        _safe_add_column(
            cursor,
            "operator_queue",
            column,
            f"ALTER TABLE operator_queue ADD COLUMN {column} TEXT",
            log_msg=f"Adding {column} to operator_queue for the replace link (#3247)",
        )
    conn.commit()


def _migrate_channel_report_client(cursor, conn):
    """ent#457 review — WHICH client a portal channel context belongs to.

    ``source_channel_agent`` (ent#265) records the agent whose binding owns the
    context; nothing recorded the HUMAN. That was fine while every channel leg
    delivered to a chat identified only by a chat id, but the portal leg files
    into a per-client thread, and its authorization to do so came from a guard
    that checks the AGENT — ``_inherited_channel_context`` refuses only when
    ``parent_agent != agent_principal``.

    So for an agent A shared with clients X and Y, A could pass the execution id
    of one of X's portal turns while serving Y: the guard passes (same agent),
    the child inherits X's session, and its terminal reports into X's thread
    with a body A chose. A is a single agent holding both clients' data, so that
    is a cross-client disclosure between two different people.

    The client identity therefore has to ride WITH the channel context rather
    than be re-derived from it. ``source_user_email`` was rejected as a carrier:
    ``routers/public_memory.py`` reads it to decide whose MEM-001 memory blob a
    turn writes into, so overloading it would silently redirect memory writes.

    Nullable, no default: every pre-existing row reports NULL, and the portal
    resolver fails CLOSED on NULL rather than delivering unverified.

    Mirrored by Alembic 0048_channel_report_client for PostgreSQL.
    """
    _safe_add_column(
        cursor,
        "schedule_executions",
        "source_channel_client",
        "ALTER TABLE schedule_executions ADD COLUMN source_channel_client TEXT",
    )
def _migrate_workspace_ratings(cursor, conn):
    """One-click Workspace ratings land in `agent_evaluations` (ent#366).

    Not a new table: ent#206 built this surface precisely so a score is written
    by someone other than the agent being scored, and a user rating is the one
    score that must never pass through the thing it grades. What it lacked was a
    way to say WHAT was rated — `execution_id` names a run, and a person clicks
    a message or a deliverable.

    `comment` is client-authored free text and is treated as untrusted: the read
    path strips it for an agent principal, so the rated agent sees its tallies
    and never a stranger's verbatim words (the ent#366 grooming decision).

    The UNIQUE index is what makes "changing your mind updates rather than
    appends" a property of the table rather than a race between two clicks. It
    is partial on `target_id IS NOT NULL` so the graded-run rows a Tier-0 pass
    writes — all of which have no target — are untouched.
    """
    for column, ddl in (
        ("target_kind", "ALTER TABLE agent_evaluations ADD COLUMN target_kind TEXT"),
        ("target_id", "ALTER TABLE agent_evaluations ADD COLUMN target_id TEXT"),
        ("comment", "ALTER TABLE agent_evaluations ADD COLUMN comment TEXT"),
        ("updated_at", "ALTER TABLE agent_evaluations ADD COLUMN updated_at TEXT"),
    ):
        _safe_add_column(
            cursor, "agent_evaluations", column, ddl,
            log_msg=f"Adding {column} to agent_evaluations for Workspace ratings (ent#366)",
        )
    cursor.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_evaluations_rating_target "
        "ON agent_evaluations(evaluator, target_kind, target_id) WHERE target_id IS NOT NULL"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_evaluations_target "
        "ON agent_evaluations(agent_name, target_kind, target_id)"
    )
    conn.commit()


def _migrate_report_audience(cursor, conn):
    """Reports gain an audience and the chat that produced them (ent#365).

    `addressed_to_email` is who the report is FOR; `portal_session_id` is the
    Workspace chat it was published in. Both are **validated columns**, not keys
    inside `payload` — the ent#364 rule, and it matters more here: `payload` is
    agent-authored free-form JSON that a client-facing renderer displays, so an
    audience buried in it would let the agent choose whose Workspace shows the
    report, and a session id buried in it would let the agent post a card into a
    conversation it was never part of. The addressee is checked against the
    agent's own roster at the publish boundary; the session is resolved
    server-side from the publishing turn and never read from the request.

    Nullable with no default, so every existing row keeps meaning what it meant:
    an operator-scoped report, tied to no chat.
    """
    _safe_add_column(
        cursor,
        "agent_reports",
        "addressed_to_email",
        "ALTER TABLE agent_reports ADD COLUMN addressed_to_email TEXT",
        log_msg="Adding addressed_to_email to agent_reports for Workspace deliverables (ent#365)",
    )
    _safe_add_column(
        cursor,
        "agent_reports",
        "portal_session_id",
        "ALTER TABLE agent_reports ADD COLUMN portal_session_id TEXT",
        log_msg="Adding portal_session_id to agent_reports for Workspace deliverables (ent#365)",
    )
    # The Workspace reads by (addressee, agent) and by (addressee, session); an
    # unindexed scan of a table the retention sweep lets grow to 90 days of
    # fleet-wide reports is not a list view.
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_reports_audience "
        "ON agent_reports(addressed_to_email, agent_name, created_at)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_reports_portal_session "
        "ON agent_reports(portal_session_id, created_at)"
    )
    conn.commit()


def _migrate_portal_chat_state(cursor, conn):
    """Per-user star + read cursor for Workspace chats (ent#359).

    A star belongs to the person who starred it, and a room is shared between
    several people — so this cannot be a column on the chat row without one
    user's star appearing in everyone else's sidebar. Keyed by the caller's own
    email, which makes the row itself the per-user scope.

    ``chat_kind`` distinguishes a portal thread from a room: the two id spaces
    are independent, so the pair is the key, not the id alone.
    """
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS enterprise_portal_chat_state (
            client_email TEXT NOT NULL,
            chat_kind TEXT NOT NULL,
            chat_id TEXT NOT NULL,
            starred_at TEXT,
            last_read_at TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (client_email, chat_kind, chat_id)
        )
        """
    )
    conn.commit()


def _migrate_executions_started_at_index(cursor, conn):
    """ent#653 — standalone `started_at` index on `schedule_executions`.

    The admin path of every fleet read (`GET /api/executions`, the enterprise
    execution search) carries no `agent_name` filter, so the composite
    `idx_executions_agent_started` never applies and `ORDER BY started_at DESC
    LIMIT n` was a full scan + sort. Portable DDL; the PostgreSQL track adds the
    same index in Alembic `0064_executions_search_indexes` alongside the
    trigram (pg_trgm) indexes the search itself rides, which SQLite cannot
    express and therefore does not get.
    """
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_executions_started_at "
        "ON schedule_executions(started_at DESC)"
    )
    conn.commit()


def _migrate_portal_file_dismissals_table(cursor, conn):
    """Per-viewer dismissal of an agent-shared file (#2582 / ent#548).

    ``agent_shared_files`` has no audience column, so ``portal_documents`` lists
    every active share of an agent to every rostered client. "Remove it from MY
    list" therefore needs its own storage — and the one generic per-user
    preference store (``user_ui_preferences``) is FK'd to ``users.id``, which a
    Workspace client has no row in.

    Keyed by the caller's own email, which makes the row itself the per-viewer
    scope; ``file_id`` is deliberately never validated on write (a 404 for an
    unknown id would be an existence oracle over every share in the install —
    OSS invariant #8, the same fork ``set_chat_star`` resolved), and a row cap
    bounds the write instead. ``agent_name`` is what makes the row follow the
    agent's lifecycle through ``AGENT_REFS``.
    """
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS portal_file_dismissals (
            client_email TEXT NOT NULL,
            file_id TEXT NOT NULL,
            agent_name TEXT NOT NULL,
            dismissed_at TEXT NOT NULL,
            PRIMARY KEY (client_email, file_id)
        )
        """
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_portal_file_dismissals_file "
        "ON portal_file_dismissals(file_id)"
    )
    conn.commit()


def _migrate_secret_settings_encryption(cursor, conn):
    """Encrypt the cleartext credential rows in ``system_settings`` (ent#435).

    Six settings held LIVE third-party credentials in cleartext — every DB dump,
    backup, replica and snapshot carried usable tokens, and any read path to the
    DB yielded them without needing ``CREDENTIAL_ENCRYPTION_KEY`` (CWE-312). This
    is the one-shot sweep: each value moves to an AES-256-GCM envelope under
    ``<key>_encrypted`` and the cleartext row is DELETED.

    The key NAME moves deliberately. Leaving the value encrypted in place under
    the original name would make "is this install encrypted?" unanswerable
    without decrypting every row; with the rename, the reporter's own
    verification query — ``SELECT key FROM system_settings WHERE key IN (...)``
    returning nothing — is the proof, and the ``set_setting`` guard keeps it true.

    Policy (which keys, envelope shape, skip rules) is shared verbatim with the
    PostgreSQL track via ``services.secret_settings.plan_migration``; only the
    SQL plumbing differs, because that track holds a SQLAlchemy Connection and
    this one a raw ``sqlite3`` cursor (Invariant #9).

    Hard-fails on a missing ``CREDENTIAL_ENCRYPTION_KEY``, matching the #453
    Slack sweep and every Invariant #12 helper: the backend refuses to start
    rather than leave the credentials in cleartext. ``scripts/deploy/start.sh``
    auto-generates the key (``ensure_hex32_secret``), so a supported deployment
    always has one.

    Idempotent at row level (an existing envelope is skipped) and at migration
    level (``schema_migrations``).

    **The whole sweep is ONE transaction** — a single ``conn.commit()`` after the
    loop, not a commit per row. That is the stronger property and it is
    deliberate: a crash mid-sweep rolls back every row, so the install is never
    left with three of six credentials migrated and the runner never records the
    migration as applied. Do not "fix" this into a per-row commit; that would
    trade all-or-nothing for a partially-converted state whose only recovery is
    the read-path lazy migration. Either way no credential is ever lost — the
    encrypted row is written before the cleartext row is deleted — but rollback
    is cleaner than convergence.

    NOTE for operators: this protects the DB going forward. Historical backups
    still contain the plaintext, so the affected tokens should be ROTATED —
    see docs/migrations/SECRET_SETTINGS_ENCRYPTION_2026-08.md.
    """
    from services.secret_settings import SECRET_SETTING_KEYS, plan_migration

    cursor.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='system_settings'"
    )
    if not cursor.fetchone():
        logger.info("ent#435 migration: system_settings absent, skipping")
        return

    placeholders = ",".join("?" for _ in SECRET_SETTING_KEYS)
    keys = sorted(SECRET_SETTING_KEYS)
    cursor.execute(
        f"SELECT key, value FROM system_settings WHERE key IN ({placeholders})", keys
    )
    rows = cursor.fetchall()

    # Raises ValueError if CREDENTIAL_ENCRYPTION_KEY is unset — but only once we
    # know there is something to encrypt, so a fresh install with no credential
    # rows is never blocked from booting by a key it does not yet need.
    plan = plan_migration(rows) if rows else []

    now = utc_now_iso()
    for legacy_key, encrypted_key, envelope in plan:
        cursor.execute(
            "INSERT INTO system_settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
            "updated_at = excluded.updated_at",
            (encrypted_key, envelope, now),
        )
        cursor.execute("DELETE FROM system_settings WHERE key = ?", (legacy_key,))
    conn.commit()

    if plan:
        # Names only — never values (the G-04 rule: a violation record must not
        # become a second copy of the secret).
        logger.warning(
            "ent#435 migration: encrypted %d cleartext credential setting(s): %s. "
            "ROTATE these credentials — historical backups still hold the plaintext.",
            len(plan),
            ", ".join(sorted(k for k, _, _ in plan)),
        )
    else:
        logger.info(
            "ent#435 migration: no cleartext credential settings found (%d row(s) "
            "already encrypted or empty)",
            len(rows),
        )


def _migrate_shared_sessions_tables_to_oss(cursor, conn):
    """Adopt the multi-agent room tables onto the OSS track (ent#443).

    The `shared_sessions` module moved from the entitled enterprise seam into
    OSS core, so its three tables move from `enterprise_schema_migrations` to
    `schema_migrations`.

    ADOPTION, NOT CREATION — the `_migrate_client_portal_tables_to_oss`
    contract, for the same reason. On every existing entitled install these
    tables already exist, created by the enterprise runner, and carry live room
    transcripts; "no data migration, no lost rooms" is an acceptance criterion
    of the move. Every statement is IF NOT EXISTS, so this is a NO-OP there and
    does real work only on a fresh or community build.

    The `enterprise_` table-name prefix is therefore load-bearing history, not a
    licensing claim: renaming would be exactly the data migration this forbids.

    The enterprise Alembic revision `0011_shared_sessions` stays in place on its
    own line — deleting it would break that chain — and is likewise idempotent.

    Mirrored by Alembic `0044_shared_sessions_oss` and the DDL in `db/schema.py`.
    """
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS enterprise_rooms (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            topic TEXT,
            created_by TEXT,
            status TEXT NOT NULL DEFAULT 'open',
            stop_reason TEXT,
            max_messages INTEGER NOT NULL DEFAULT 60,
            max_cost_usd REAL,
            expires_at TEXT,
            created_at TEXT NOT NULL,
            closed_at TEXT
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS enterprise_room_participants (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            room_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            identity TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'member',
            joined_at TEXT NOT NULL,
            left_at TEXT,
            last_read_seq INTEGER NOT NULL DEFAULT 0,
            cached_session_id TEXT,
            consecutive_resume_failures INTEGER NOT NULL DEFAULT 0,
            UNIQUE(room_id, kind, identity)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS enterprise_room_messages (
            id TEXT PRIMARY KEY,
            room_id TEXT NOT NULL,
            seq INTEGER NOT NULL,
            sender_kind TEXT NOT NULL,
            sender_identity TEXT,
            kind TEXT NOT NULL DEFAULT 'message',
            mentions TEXT,
            content TEXT NOT NULL,
            execution_id TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(room_id, seq)
        )
    """)
    for index_sql in (
        "CREATE INDEX IF NOT EXISTS idx_rooms_status ON enterprise_rooms(status)",
        "CREATE INDEX IF NOT EXISTS idx_room_participants_room "
        "ON enterprise_room_participants(room_id)",
        "CREATE INDEX IF NOT EXISTS idx_room_participants_identity "
        "ON enterprise_room_participants(kind, identity)",
        "CREATE INDEX IF NOT EXISTS idx_room_messages_room_seq "
        "ON enterprise_room_messages(room_id, seq)",
    ):
        cursor.execute(index_sql)
    conn.commit()


def _migrate_execution_turn_integrity(cursor, conn):
    """#2467: queryable turn-integrity flags on the execution row.

    A ``claude --print`` turn that ends with a background shell still running
    is killed by the CLI ~5s after exit; the kill is reported in the stream the
    agent forwards as ``execution_log``, but the row recorded a clean
    ``success`` with no structured trace. ``turn_integrity`` is a nullable
    TEXT JSON object derived backend-side at terminal write
    (``services/execution_integrity.py``), carrying
    ``background_tasks_killed`` (structural kill records: id/type/origin/
    status — never description or command text, the #2127 privacy rule) and
    ``background_tasks_pending_at_exit`` (the waited-path counter that was
    previously reported in metadata but persisted nowhere).

    NULL means "no evidence" (healthy run, or a transcript shape without the
    events) — never "verified healthy" (the ``clone_status`` convention).
    Mirrored by Alembic ``0049_execution_turn_integrity``.
    """
    _safe_add_column(
        cursor,
        "schedule_executions",
        "turn_integrity",
        "ALTER TABLE schedule_executions ADD COLUMN turn_integrity TEXT",
        log_msg="Adding turn_integrity column to schedule_executions...",
    )
    conn.commit()


def _migrate_agent_canvases_table(cursor, conn):
    """Create agent_canvases (ent#438).

    The durable agent canvas — one row per (agent_name, canvas_id), so a write
    is an upsert and the surface is addressable. Schema is also in
    db/schema.py for fresh installs; this handles existing ones. Idempotent.
    Mirrored by Alembic revision 0050_agent_canvases for PostgreSQL.
    """
    cursor.execute("PRAGMA table_info(agent_canvases)")
    if cursor.fetchall():
        return  # already created (fresh-install path via init_schema)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS agent_canvases (
            agent_name TEXT NOT NULL,
            canvas_id TEXT NOT NULL,
            title TEXT,
            blocks TEXT NOT NULL,
            audience TEXT NOT NULL DEFAULT 'operator',
            schema_version INTEGER DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            updated_by_execution_id TEXT,
            PRIMARY KEY (agent_name, canvas_id)
        )
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_canvases_agent "
        "ON agent_canvases(agent_name, updated_at DESC)"
    )
    conn.commit()


def _migrate_agent_canvases_template(cursor, conn):
    """ent#537 — a canvas may declare a starter layout by name.

    `agent_canvases.template` holds 'dashboard' | 'report' | 'brief' |
    'status-board', or NULL for the stacked default every pre-#537 row keeps.
    A property of the SURFACE (like `audience`), so a column rather than a key
    inside `blocks`; the per-block `slot` that fills a layout lives in the
    blocks JSON because it travels with the block through `patch_canvas`.
    No backfill: NULL is the honest reading of a row nobody laid out.

    Mirrored by the Alembic revision 0054_agent_canvases_template.
    """
    _safe_add_column(
        cursor,
        "agent_canvases",
        "template",
        "ALTER TABLE agent_canvases ADD COLUMN template TEXT",
    )
    conn.commit()


def _migrate_agent_canvases_pinned(cursor, conn):
    """ent#553 — a human may pin a canvas so it stays at the top of the pile.

    `agent_canvases.pinned` is 0/1, default 0, and is written ONLY by the
    human-facing pin route — never by the agent write path. The distinction is
    the point: `audience` is the agent's decision about who may read a canvas,
    `pinned` is the reader's decision about what they want to see first, and an
    agent that could pin itself to the top would defeat the ordering the pin
    exists to give the person.

    NOT NULL DEFAULT 0 so every pre-#553 row reads as unpinned without a
    backfill pass.

    Mirrored by the Alembic revision 0059_agent_canvases_pinned.
    """
    _safe_add_column(
        cursor,
        "agent_canvases",
        "pinned",
        "ALTER TABLE agent_canvases ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0",
    )
    conn.commit()


def _migrate_execution_open_canvas(cursor, conn):
    """ent#555 — which canvas the user had open when they sent a turn.

    A per-turn CONTEXT field of exactly the shape `source_channel*` already
    has on this table: stamped at dispatch, read by the surfaces that need to
    know what the turn was about. It never widens what the agent may reach —
    the boundary that stamps it validates the canvas belongs to that agent.

    Mirrored by the Alembic revision 0061_execution_open_canvas.
    """
    _safe_add_column(
        cursor,
        "schedule_executions",
        "open_canvas_id",
        "ALTER TABLE schedule_executions ADD COLUMN open_canvas_id TEXT",
    )
    conn.commit()


def _migrate_execution_chain_depth(cursor, conn):
    """#2806 — how many agent-to-agent hops deep this execution is.

    Stamped at dispatch on the child row of an agent-principal call as
    `1 + MAX(chain_depth)` over the calling agent's running rows; NULL (read
    as 0) on every root. The chain-depth guard reads it to refuse a hop past
    `inter_agent_max_chain_depth`. Nullable with no default, so existing rows
    are roots and no backfill is needed.

    Mirrored by the Alembic revision 0077_execution_chain_depth.
    """
    _safe_add_column(
        cursor,
        "schedule_executions",
        "chain_depth",
        "ALTER TABLE schedule_executions ADD COLUMN chain_depth INTEGER",
    )
    conn.commit()


def _migrate_loop_chain_depth(cursor, conn):
    """#2973 — the inter-agent chain depth a loop inherits from its starter.

    Captured when an agent principal starts the loop and stamped on every
    iteration's execution row, because later iterations run after the
    starter's own turn has ended and its running rows can no longer be read.
    NULL on a loop started by a human (a root). Nullable, no backfill.

    Mirrored by the Alembic revision 0084_agent_loops_chain_depth.
    """
    _safe_add_column(
        cursor,
        "agent_loops",
        "chain_depth",
        "ALTER TABLE agent_loops ADD COLUMN chain_depth INTEGER",
    )
    conn.commit()


def _migrate_agent_canvas_shares_table(cursor, conn):
    """ent#554 — share links for a canvas.

    A separate table rather than a typed row in `agent_public_links`: nothing
    in that table's read path filters on `type`, so a canvas row there would
    also be a working public-CHAT token. See the DDL comment in db/schema.py.

    Mirrored by the Alembic revision 0060_agent_canvas_shares.
    """
    cursor.execute("PRAGMA table_info(agent_canvas_shares)")
    if cursor.fetchall():
        return
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS agent_canvas_shares (
            id TEXT PRIMARY KEY,
            agent_name TEXT NOT NULL,
            canvas_id TEXT NOT NULL,
            token TEXT UNIQUE NOT NULL,
            scope TEXT NOT NULL DEFAULT 'authorized',
            created_by TEXT,
            created_at TEXT NOT NULL,
            expires_at TEXT,
            revoked_at TEXT,
            last_viewed_at TEXT,
            view_count INTEGER NOT NULL DEFAULT 0
        )
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_canvas_shares_token "
        "ON agent_canvas_shares(token)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_canvas_shares_canvas "
        "ON agent_canvas_shares(agent_name, canvas_id)"
    )
    conn.commit()


def _migrate_portal_session_title_source(cursor, conn):
    """ent#473 — which hand wrote a Workspace thread's title.

    `enterprise_portal_sessions.title` is written by three hands: the derived
    fallback (`touch_portal_session`, first message prefix), the ent#186
    generated title, and — from ent#473 — a person renaming the chat. The
    generator must never overwrite a person's title, and the ent#473 second
    pass has to know whether the first attempt landed at all, so the hand is
    recorded beside the value: NULL = derived fallback (or any row that
    predates this column), 'generated', 'user'.

    No backfill, deliberately: a pre-#473 title keeps working exactly as
    before (AC "existing threads keep their titles; no migration"), and NULL is
    the honest reading of a row nobody can attribute.

    Mirrored by the Alembic revision 0052_portal_session_title_source.
    """
    _safe_add_column(
        cursor,
        "enterprise_portal_sessions",
        "title_source",
        "ALTER TABLE enterprise_portal_sessions ADD COLUMN title_source TEXT",
    )
    conn.commit()


def _migrate_user_ui_preferences_table(cursor, conn):
    """Create user_ui_preferences (trinity-enterprise#413, OSS-core).

    Per-user UI state that used to live in browser-global localStorage — the
    Dashboard Grid layout, tile prefs and org toggles first. One row per
    (user_id, key); the value is an opaque JSON object, size-capped at the
    service. Schema is also in db/schema.py for fresh installs; this handles
    existing ones. Idempotent. Mirrored by Alembic revision
    0053_user_ui_preferences for PostgreSQL.
    """
    cursor.execute("PRAGMA table_info(user_ui_preferences)")
    if cursor.fetchall():
        return  # already created (fresh-install path via init_schema)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_ui_preferences (
            user_id INTEGER NOT NULL,
            key TEXT NOT NULL,
            value_json TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (user_id, key),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)

def _migrate_portal_messages_voice_source(cursor, conn):
    """ent#534 — a Workspace voice call's turns land in the chat, marked spoken.

    Two nullable columns on `enterprise_portal_messages`: `source` (NULL for a
    typed turn, 'voice' for one spoken in a call) and `voice_call_id` (the voice
    session id, so one call's rows group into a single collapsed block). Both
    are written by the platform only — no client request carries them.

    A per-row call id rather than a header row, deliberately: `get_portal_messages`
    reads the newest 100 rows, and a 30-minute call is ~180, so anything keyed on
    an opener row falls apart exactly when the call was long enough to matter.

    Additive, no backfill: every existing row is a typed turn (`source IS NULL`).
    Mirrored by the Alembic revision 0057_portal_messages_voice_source.
    """
    _safe_add_column(
        cursor,
        "enterprise_portal_messages",
        "source",
        "ALTER TABLE enterprise_portal_messages ADD COLUMN source TEXT",
    )
    _safe_add_column(
        cursor,
        "enterprise_portal_messages",
        "voice_call_id",
        "ALTER TABLE enterprise_portal_messages ADD COLUMN voice_call_id TEXT",
    )
    conn.commit()


def _migrate_portal_messages_attachments(cursor, conn):
    """#3265 — a sent Workspace message shows what was attached to it.

    One nullable column on `enterprise_portal_messages`: `attachments`, a JSON
    list on a user turn — `{filename, size_bytes, mime_type}` for an upload the
    server found in the sender's inbox, `{filename, failed, error}` for one that
    did not land. Without it the chips cleared at send and nothing on the row
    said a file went with the message, so a reload could not show it either.

    Additive, no backfill: no existing row recorded what it carried.
    Mirrored by the Alembic revision 0092_portal_messages_attachments.
    """
    _safe_add_column(
        cursor,
        "enterprise_portal_messages",
        "attachments",
        "ALTER TABLE enterprise_portal_messages ADD COLUMN attachments TEXT",
    )
    conn.commit()


def _migrate_portal_messages_execution_id(cursor, conn):
    """#3166 — each Workspace message names the turn that wrote it.

    One nullable column on `enterprise_portal_messages`. Two turns on one thread
    (the chat open in two tabs) wrote replies the client could not tell apart,
    so a tab could show the other turn's answer as its own. Additive, no
    backfill: old rows stay NULL and the client keeps its old matching for them.
    Mirrored by the Alembic revision 0095_portal_messages_execution_id.
    """
    _safe_add_column(
        cursor,
        "enterprise_portal_messages",
        "execution_id",
        "ALTER TABLE enterprise_portal_messages ADD COLUMN execution_id TEXT",
    )
    conn.commit()


def _migrate_portal_session_main_chat(cursor, conn):
    """ent#523 — the pinned Main chat, and the tombstone Reset leaves behind.

    Every (user, agent) pair has one **Main** chat: the place the agent reaches
    you when no conversation named itself. `is_main` marks it; `archived_at`
    marks the one Reset retired, which stays an ordinary past chat — readable,
    resumable, renameable — and simply stops being that place.

    The partial unique index is the point of the migration, not an
    afterthought. `ensure_main_session` is reachable from two request paths and
    runs in every uvicorn worker, so a check-then-insert races two Mains into
    existence for one pair, after which "the pinned first tab" has no single
    answer. The predicate `WHERE is_main = 1` is load-bearing: an archived row
    keeps its (agent, client) pair forever, so an unconditional unique index
    would refuse the SECOND Reset.

    No backfill, deliberately. Every existing row reads `is_main = 0` and Main
    is created lazily on the next visit — the same shape as ent#473's
    `title_source`. Backfilling would have to pick one existing thread as Main
    for every pair on the instance, and "the chat that happened to be most
    recent when we migrated" is not a fact anyone asked for.

    Mirrored by the Alembic revision 0055_portal_session_main_chat.
    """
    _safe_add_column(
        cursor,
        "enterprise_portal_sessions",
        "is_main",
        "ALTER TABLE enterprise_portal_sessions ADD COLUMN is_main INTEGER NOT NULL DEFAULT 0",
    )
    _safe_add_column(
        cursor,
        "enterprise_portal_sessions",
        "archived_at",
        "ALTER TABLE enterprise_portal_sessions ADD COLUMN archived_at TEXT",
    )
    cursor.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_portal_sessions_main "
        "ON enterprise_portal_sessions(agent_name, client_email) WHERE is_main = 1"
    )
    conn.commit()



def _migrate_schedule_workspace_delivery(cursor, conn):
    """Let a schedule deliver its output into a Workspace conversation (ent#498).

    One nullable column, no backfill and no index. NULL — every existing row —
    is today's behaviour, and the resolver fails CLOSED on it, so an install that
    never sets the field cannot notice this ran.

    No index deliberately: the column is read only through the schedule row the
    scheduler already loaded by id, never selected on.

    Postgres counterpart: `0056_schedule_workspace_delivery`.
    """
    _safe_add_column(
        cursor, "agent_schedules", "deliver_to_workspace_email",
        "ALTER TABLE agent_schedules ADD COLUMN deliver_to_workspace_email TEXT",
        log_msg=("Adding deliver_to_workspace_email to agent_schedules for "
                 "Workspace brief delivery (ent#498)..."),
    )
    conn.commit()


def _migrate_schedule_email_results(cursor, conn):
    """ent#1391 — mail each run's result to the person who asked. Three nullable
    columns, no backfill, no index (read only through the schedule row already
    loaded by id): `email_results_user_id` (who turned it on; the address is read
    from their account at each send), `email_results_error` and
    `email_results_error_at` (why the last mail did not go). NULL mails nothing.

    Postgres counterpart: `0126_schedule_email_results`.
    """
    for name, kind in (("email_results_user_id", "INTEGER"),
                       ("email_results_error", "TEXT"),
                       ("email_results_error_at", "TEXT")):
        _safe_add_column(
            cursor, "agent_schedules", name,
            f"ALTER TABLE agent_schedules ADD COLUMN {name} {kind}",
            log_msg=f"Adding {name} to agent_schedules (ent#1391)...",
        )
    conn.commit()


def _migrate_operator_queue_raise_history(cursor, conn):
    """abilityai/trinity-enterprise#1367 — a re-raised alert keeps its age.

    Two nullable columns on `operator_queue`, written on the successor when an
    agent's alert replaces its own pending alert: `first_raised_at` (the first
    raise in the chain) and `raise_count`. No default, no backfill (a chain
    raised before the columns is counted at raise time by walking `replaces`),
    no index. Every reader falls back to `created_at` and a count of 1.

    PostgreSQL twin: Alembic `0127_operator_queue_raise_history`.
    """
    for name, kind in (("first_raised_at", "TEXT"), ("raise_count", "INTEGER")):
        _safe_add_column(
            cursor, "operator_queue", name,
            f"ALTER TABLE operator_queue ADD COLUMN {name} {kind}",
            log_msg=f"Adding {name} to operator_queue for a re-raised alert's history...",
        )
    conn.commit()


def _migrate_agent_skills_delivery_status(cursor, conn):
    """#2914 — the durable per-assignment injection verdict.

    Assigning a library skill whose name matched an agent-authored
    `.claude/skills/<name>/` used to overwrite the agent's copy and bury an
    `unmanaged_dir_overwritten` warning in the assignment response. The inject
    path now refuses to write into a directory the platform did not create and
    records `conflict` on the assignment row instead; NULL means no standing
    conflict. Recorded on the row (not derived at read time) because the
    Skills tab must show the conflict to an operator who never saw the
    injection response, and clearing it is the inject path's job on the next
    sync once the name lands.

    Mirrored by the Alembic revision 0065_agent_skills_delivery_status.
    """
    _safe_add_column(
        cursor,
        "agent_skills",
        "delivery_status",
        "ALTER TABLE agent_skills ADD COLUMN delivery_status TEXT",
    )
    conn.commit()


def _migrate_public_user_memory_writes_table(cursor, conn):
    """Write history for the per-user memory's agent_notes section (ent#637).

    A schedule that names a user (ent#498's address) may now write that user's
    MEM-001 memory from the run it triggers. The person must be able to see that
    a scheduled run touched their memory — what, when, which run — and undo it,
    so every agent-notes write through the one boundary
    (`POST /api/agents/{name}/user-memory`) records the notes before and after,
    the execution, its trigger and the schedule. This is also ent#419's third
    layer (write history with rollback), built here because this AC needed it.

    Mirrored by the Alembic revision 0066_public_user_memory_writes.
    """
    cursor.execute(
        """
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
            undone_by TEXT
        )
        """
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_public_user_memory_writes_lookup "
        "ON public_user_memory_writes(agent_name, user_email, written_at)"
    )
def _migrate_agent_role_readiness_table(cursor, conn):
    """The agent owner's readiness stamp for a role companion (ent#527 / #663).

    `template.yaml`'s `x-role.status` is agent-writable, and the 2026-09-20
    ruling is that only the agent OWNER flips a companion `calibrating → ready`
    and the agent never can — so the stamp lives here, platform-side: one row
    per agent with the state, when it changed and who flipped it. A template
    that says `ready` with no row here is shown as calibrating.

    Mirrored by the Alembic revision 0067_agent_role_readiness.
    """
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_role_readiness (
            agent_name TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            changed_at TEXT NOT NULL,
            changed_by TEXT NOT NULL
        )
        """
    )
    conn.commit()


def _migrate_agent_shared_files_audience(cursor, conn):
    """A shared file is for the person the turn was for (trinity-enterprise#549).

    `agent_shared_files` was scoped by agent alone, so the Workspace Files tab
    listed every active share of an agent to everyone on its roster — a file
    made in one person's chat appeared, download link included, in another
    person's tab. Third occurrence of one class (asks ent#428, reports ent#365):
    a table scoped by an owning entity gains a per-person dimension.

    `addressed_to_email` decides whose Files tab lists the row.
    `addressed_to_channel` is the channel identity (`whatsapp:+…`) and is DISPLAY
    ONLY — the owner's panel shows it and no reader filters on it.
    `audience_source` records how the addressee was decided (turn | override |
    channel | none | ambiguous), so "nobody" and "could not tell" stay
    distinguishable for the person reading the owner's panel.

    All three are nullable with NO default and there is no backfill, on purpose:
    NULL email + NULL channel means "the owner only", which is exactly what an
    existing row has to become — its recipient is unknowable, and every share
    expires within seven days. The same call ent#365 made for reports.
    """
    for column in ("addressed_to_email", "addressed_to_channel", "audience_source"):
        _safe_add_column(
            cursor,
            "agent_shared_files",
            column,
            f"ALTER TABLE agent_shared_files ADD COLUMN {column} TEXT",
            log_msg=f"Adding {column} to agent_shared_files — a shared file has an addressee (ent#549)",
        )
    conn.commit()

def _migrate_metric_definitions_table(cursor, conn):
    """trinity-enterprise#477 — the declared metric registry.

    One row per metric an agent's `template.yaml metrics:` block declares.
    `UNIQUE(agent_name, name)` is the conflict target `MetricDefinitionOperations
    .reconcile` upserts against — without it two workers reconciling the same
    agent concurrently would each insert, and ent#478 would then find two
    definitions for one point name.

    No CHECK constraints on the enum columns: `test_1819_rename_cascade_parity`
    seeds a placeholder row per AGENT_REFS table from NOT NULL introspection,
    and a CHECK would break that seed. The enums are enforced by the one
    reader (`services/template_metrics.py`).

    Mirrored by the Alembic revision 0069_metric_definitions.
    """
    cursor.execute("PRAGMA table_info(metric_definitions)")
    if cursor.fetchall():
        return
    cursor.execute("""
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
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_metric_definitions_agent_status "
        "ON metric_definitions(agent_name, status)"
    )
    conn.commit()


def _migrate_metric_points_table(cursor, conn):
    """trinity-enterprise#478 — the recorded metric point store.

    Append-only: `record_metrics` INSERTs, the retention sweep DELETEs by ts
    range, nothing UPDATEs. The primary key IS the point identity
    `(agent_name, ts, idempotency_key)` where `idempotency_key` is
    `sha256(metric \0 ts \0 canonical_dims)` — so a re-POSTed observation
    conflicts with itself and `on_conflict_do_nothing` drops it, with no
    surrogate id and no second unique index to keep in order.

    `dims` is TEXT here and JSONB on PostgreSQL: the shared DDL in
    `db/schema.py` carries the `/* pg:JSONB */` marker that
    `to_postgres_table_ddl` rewrites, and the Alembic twin writes JSONB
    directly.

    No CHECK constraints — `test_1819_rename_cascade_parity` seeds a
    placeholder row per AGENT_REFS table from NOT NULL introspection and a
    CHECK would break that seed. The value/type rules belong to the one writer
    (`services/metric_points_service.py`).

    Mirrored by the Alembic revision 0070_metric_points.
    """
    cursor.execute("PRAGMA table_info(metric_points)")
    if cursor.fetchall():
        return
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS metric_points (
            agent_name TEXT NOT NULL,
            metric TEXT NOT NULL,
            ts TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            value_numeric DOUBLE PRECISION,
            value_text TEXT,
            dims TEXT,
            execution_id TEXT,
            created_at TEXT NOT NULL,
            PRIMARY KEY (agent_name, ts, idempotency_key)
        )
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_metric_points_agent_metric_ts "
        "ON metric_points(agent_name, metric, ts DESC)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_metric_points_ts ON metric_points(ts)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_metric_points_agent_created "
        "ON metric_points(agent_name, created_at)"
    )
    conn.commit()


def _migrate_seat_decisions_table(cursor, conn):
    """The seat-level decision record (trinity-enterprise#638, ruling R25).

    Why a thing was approved, deferred or killed — the alternatives that were
    live, the criterion that discriminated, who decided (role and person),
    `review_by`, and what would reverse it — owned by the seat
    (`agent_name` × `seat_email`, the ent#637 memory scope). Correction
    supersedes rather than edits; expiry is computed from `review_by` on read.

    Mirrored by the Alembic revision 0071_seat_decisions.
    """
    cursor.execute(
        """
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
        """
    )
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_seat_decisions_seat ON seat_decisions(agent_name, seat_email, status)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_seat_decisions_review ON seat_decisions(agent_name, review_by)")
    conn.commit()

def _migrate_seat_ask_class_state_table(cursor, conn):
    """The autonomy dial's earned half (trinity-enterprise#641, P12).

    One row per (agent, seat, ask class) recording what was EARNED — the state,
    the evidence, and when that evidence expires. The instance LEVEL is not a
    table: it is one validated `system_settings` key
    (`autonomy_dial_service.LEVEL_KEY`). The live conjuncts (level, the agent's
    autonomy switch, the clock) are read, never written.

    Mirrored by the Alembic revision 0113_seat_ask_class_state.
    """
    cursor.execute(
        """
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
        """
    )
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_seat_ask_class_state_seat ON seat_ask_class_state(agent_name, seat_email)")
    conn.commit()


def _migrate_agent_capability_grants(cursor, conn):
    """trinity-enterprise#596 — only designated agents may change an agent's skills.

    Two changes, one concern:

    * ``agent_capability_grants`` — a capability an instance admin grants to a
      named agent. ``skills.manage`` is the first: a holder may change skills on
      any agent its owner holds, itself included; every other agent key is
      refused on both. A row, not a column on ``agent_ownership``, so who granted
      it and when is answerable, and later capabilities share the seam.
    * ``agent_skills.assigned_by_agent`` — the agent that made an assignment,
      NULL for a human. ``assigned_by`` has only ever recorded the owner's
      username, which made "the agent did it" indistinguishable from "the person
      did it" (Tandem R29).

    Additive only: no existing row changes meaning. Nobody holds the grant on
    upgrade — that is the ruling (default-deny), and the refusal names the
    Settings surface where an admin grants it.

    Mirrored by the Alembic revision 0072_agent_capability_grants.
    """
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_capability_grants (
            agent_name TEXT NOT NULL,
            capability TEXT NOT NULL,
            granted_by TEXT NOT NULL,
            granted_at TEXT NOT NULL,
            PRIMARY KEY (agent_name, capability)
        )
        """
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_capability_grants_cap "
        "ON agent_capability_grants(capability)"
    )
    _safe_add_column(
        cursor,
        "agent_skills",
        "assigned_by_agent",
        "ALTER TABLE agent_skills ADD COLUMN assigned_by_agent TEXT",
    )
    conn.commit()


def _migrate_workspace_suggestion_feedback_table(cursor, conn):
    """Accept/dismiss of a Workspace suggestion (trinity-enterprise#465).

    Per viewer + agent + suggestion key. A dismissal holds while the suggestion's
    state fingerprint is unchanged (`dismissed_fingerprint`); an accept is
    counted for usefulness and never hides anything. Named generically, with a
    `surface` column, so the post-action next-step tier shares this one
    dismissal model rather than growing a second table. Additive only.

    Mirrored by the Alembic revision 0078_workspace_suggestion_feedback.
    """
    cursor.execute(
        """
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
        """
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_workspace_suggestion_feedback_agent "
        "ON workspace_suggestion_feedback(agent_name)"
    )
    conn.commit()


def _migrate_portal_messages_unread_index(cursor, conn):
    """#3064 — cover the Workspace unread count's message arm.

    `count_unread_by_session` runs on every 20s Workspace poll and filtered
    `enterprise_portal_messages` by viewer + `role = 'assistant'` + thread +
    `created_at` with no index leading on the viewer, so SQLite scanned the
    whole table. Index-only: no column, no data, no behaviour change.
    PostgreSQL half: Alembic `0081_portal_messages_unread_idx`.
    """
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_portal_messages_unread "
        "ON enterprise_portal_messages(client_email, role, session_id, created_at)"
    )


def _migrate_execution_conversation_key(cursor, conn):
    """#2843 — one turn per conversation at a time on the pull queue.

    `schedule_executions.conversation_key` names the conversation a queued turn
    continues; the partial unique index allows at most one `running` row per
    (agent, key). Nullable, no backfill: existing rows carry no guard.
    PostgreSQL half: Alembic `0083_execution_conversation_key`.
    """
    _safe_add_column(
        cursor,
        "schedule_executions",
        "conversation_key",
        "ALTER TABLE schedule_executions ADD COLUMN conversation_key TEXT",
    )
    cursor.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_executions_one_running_turn "
        "ON schedule_executions(agent_name, conversation_key) "
        "WHERE status = 'running' AND conversation_key IS NOT NULL"
    )
    conn.commit()



def _migrate_execution_chat_session_id(cursor, conn):
    """#3380 — a /chat turn names the thread it answers.

    One nullable column on `schedule_executions`. The #2944 watchdog claims a
    finished turn whose waiting connection a restart destroyed; without the
    thread it could finalize the row but not write the reply into it.
    Nullable, no backfill: old rows stay NULL and recover as before.
    PostgreSQL half: Alembic `0106_execution_chat_session_id`.
    """
    _safe_add_column(
        cursor,
        "schedule_executions",
        "chat_session_id",
        "ALTER TABLE schedule_executions ADD COLUMN chat_session_id TEXT",
    )
    conn.commit()


def _migrate_execution_continues_execution_id(cursor, conn):
    """trinity-enterprise#1225 — a continuation turn names the turn it continues.

    One nullable column on `schedule_executions`. A wake, an ask resume or
    ending and a gate notice carry nobody on the row; the platform records the
    turn they continue so they are rated as that turn, and a delegated callee
    row records the caller's turn the wake later continues. Nullable, no
    backfill: old rows stay NULL and are rated as before.
    PostgreSQL half: Alembic `0124_execution_continues_execution_id`.
    """
    _safe_add_column(
        cursor,
        "schedule_executions",
        "continues_execution_id",
        "ALTER TABLE schedule_executions ADD COLUMN continues_execution_id TEXT",
    )
    conn.commit()


def _migrate_execution_source_matched_user(cursor, conn):
    """abilityai/trinity-enterprise#1625 — a door records the account it matched.

    One nullable column on `schedule_executions`. A channel DM, a public-link
    session and a keyless MCP caller carry no `source_user_id`; when the door's
    verified address matches an account with access to the agent, the door
    records that account here at dispatch and the row is rated as it. Nullable,
    no backfill: old rows stay NULL and are rated as before.
    PostgreSQL half: Alembic `0128_execution_source_matched_user`.
    """
    _safe_add_column(
        cursor,
        "schedule_executions",
        "source_matched_user_id",
        "ALTER TABLE schedule_executions ADD COLUMN source_matched_user_id INTEGER",
    )
    conn.commit()


def _migrate_idempotency_claim_token(cursor, conn):
    """#3298 — an idempotency claim names its owner.

    One nullable column on `idempotency_keys`. A claim left `in_flight` by a dead
    process can now be reclaimed safely: attach/complete/release compare-and-set
    on the token, so the original request, if it was only slow, cannot overwrite
    or delete the reclaimer's row. Nullable, no backfill: a pre-existing claim
    has no token and is matched by `IS NULL`.
    PostgreSQL half: Alembic `0105_idempotency_claim_token`.
    """
    _safe_add_column(
        cursor,
        "idempotency_keys",
        "claim_token",
        "ALTER TABLE idempotency_keys ADD COLUMN claim_token TEXT",
    )
    conn.commit()

def _migrate_metric_points_restatement(cursor, conn):
    """trinity-enterprise#729 — a corrected value restates its row (R45).

    `revision` counts accepted corrections (0 at insert); `recorded_at` is the
    write time of the value the row holds. Both are written by the store, never
    by a caller.

    * `revision BIGINT NOT NULL DEFAULT 0` — existing rows read 0, and a writer
      from before this change (a rollback, or a checkout switched back) still
      inserts. BIGINT because it is a monotonic counter (SQLite: one 64-bit
      affinity either way).
    * `recorded_at TEXT` — nullable, NO backfill: NULL means "written before
      ent#729", whose write time is `created_at`. A backfill would buy nothing
      a reader can rely on (the rollback writer inserts NULL anyway) and would
      rewrite the whole table at boot.

    Mirrored by the Alembic revision 0086_metric_points_restatement.
    """
    _safe_add_column(
        cursor,
        "metric_points",
        "revision",
        "ALTER TABLE metric_points ADD COLUMN revision BIGINT NOT NULL DEFAULT 0",
    )
    _safe_add_column(
        cursor,
        "metric_points",
        "recorded_at",
        "ALTER TABLE metric_points ADD COLUMN recorded_at TEXT",
    )
    conn.commit()


def _migrate_ent720_email_identity(cursor, conn):
    """trinity-enterprise#720 — a sign-in email is unique, and a code has a purpose.

    1. `email_login_codes.purpose` (NULL = sign-in; `email_bind:<user id>` for
       the mailbox proof a bind now requires).
    2. Resolve pre-existing duplicate `users.email` values, then add
       `idx_users_email_unique ON users(lower(email)) WHERE email IS NOT NULL`.
       Blank addresses become NULL first (they would collide under the index).
       Per lower-cased address the EARLIEST-created account keeps it; the others
       are set to NULL and named by USERNAME only in the log — the address itself
       never is. Duplicates only exist because nothing stopped them; the oldest
       row is the original owner.

    Idempotent; a fresh install whose tables do not exist yet on the first pass
    gets both from `db/schema.py`. PostgreSQL half: Alembic
    `0085_ent720_email_identity` (same decision function, `resolve_duplicate_emails`).
    """
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='email_login_codes'")
    if cursor.fetchone():
        cursor.execute("PRAGMA table_info(email_login_codes)")
        if "purpose" not in {r[1] for r in cursor.fetchall()}:
            cursor.execute("ALTER TABLE email_login_codes ADD COLUMN purpose TEXT")

    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='users'")
    if not cursor.fetchone():
        return
    cursor.execute("UPDATE users SET email = NULL WHERE email IS NOT NULL AND TRIM(email) = ''")
    # Every real `users` table carries username + created_at; a reduced legacy
    # shape (the #1160 boot fixture) lacks them, so read them only when present.
    cursor.execute("PRAGMA table_info(users)")
    cols = {r[1] for r in cursor.fetchall()}
    name_col = "username" if "username" in cols else "CAST(id AS TEXT)"
    created_col = "created_at" if "created_at" in cols else "''"
    cursor.execute(
        f"SELECT id, {name_col}, email, {created_col} FROM users WHERE email IS NOT NULL")
    losers = resolve_duplicate_emails(cursor.fetchall())
    for user_id, username in losers:
        cursor.execute("UPDATE users SET email = NULL WHERE id = ?", (user_id,))
        print(f"[ent#720] duplicate sign-in email: cleared on account '{username}' "
              "(an earlier account holds it)")
    cursor.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_unique "
        "ON users(lower(email)) WHERE email IS NOT NULL"
    )


def resolve_duplicate_emails(rows):
    """[(id, username, email, created_at)] → [(id, username)] that must LOSE
    their email: per lower-cased address, all but the earliest-created account
    (ties broken by the lower id). Shared by both migration tracks (ent#720)."""
    groups = {}
    for user_id, username, email, created_at in rows:
        groups.setdefault((email or "").strip().lower(), []).append(
            (created_at or "", user_id, username))
    losers = []
    for key, members in groups.items():
        if not key or len(members) < 2:
            continue
        members.sort()
        losers += [(uid, uname) for _, uid, uname in members[1:]]
    return losers
def _migrate_chat_session_claude_id(cursor, conn):
    """#3127 — per-user `/chat` memory on pull pilots.

    `chat_sessions.cached_claude_session_id` holds the Claude session id the
    session's next pulled `/chat` turn resumes. Nullable, no backfill: a session
    without one starts a fresh conversation.
    PostgreSQL half: Alembic `0091_chat_session_claude_id`.
    """
    _safe_add_column(
        cursor,
        "chat_sessions",
        "cached_claude_session_id",
        "ALTER TABLE chat_sessions ADD COLUMN cached_claude_session_id TEXT",
    )
    conn.commit()


def _migrate_agent_skill_sets(cursor, conn):
    """trinity-enterprise#530 — skill sets.

    * ``agent_skill_sets`` — a named set of library skills assigned to an agent.
    * ``agent_skills.individual`` — 1 (the default, so every existing row keeps
      its meaning) when the skill was assigned on its own; 0 when it is present
      only because an assigned set names it. Unassigning a set removes only its
      individual = 0 rows that no other assigned set names.

    Additive only. Mirrored by the Alembic revision 0080_agent_skill_sets.
    """
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_skill_sets (
            agent_name TEXT NOT NULL,
            set_name TEXT NOT NULL,
            source_id TEXT,
            assigned_by TEXT NOT NULL,
            assigned_by_agent TEXT,
            assigned_at TEXT NOT NULL,
            PRIMARY KEY (agent_name, set_name)
        )
        """
    )
    _safe_add_column(
        cursor,
        "agent_skills",
        "individual",
        "ALTER TABLE agent_skills ADD COLUMN individual INTEGER NOT NULL DEFAULT 1",
    )
    conn.commit()


def _migrate_role_readiness_rollout_seed(cursor, conn):
    """The readiness gate's rollout (trinity-enterprise#689), data only.

    From this release a companion's cron seat brief runs only when its owner
    stamp says `ready`. Every agent whose proactive brief fires TODAY — an
    enabled, live, seat-delivery schedule on a live agent with autonomy on (a
    schedule on an autonomy-off agent does not fire) — is stamped `ready`
    here, at the value in force (#2085), so no install changes behaviour.
    INSERT OR IGNORE: an existing stamp (an owner's `calibrating`) is never
    overwritten. `changed_by` is the rollout sentinel the role card renders as
    "carried over", not as a person. Runs once (tracked in schema_migrations).

    Mirrored by the Alembic revision 0074_role_readiness_rollout_seed.
    """
    from utils.helpers import utc_now_iso

    cursor.execute(
        """
        INSERT OR IGNORE INTO agent_role_readiness (agent_name, status, changed_at, changed_by)
        SELECT DISTINCT s.agent_name, 'ready', ?, 'rollout:ent#689'
        FROM agent_schedules s
        JOIN agent_ownership o ON o.agent_name = s.agent_name
        WHERE s.enabled = 1
          AND s.deleted_at IS NULL
          AND s.deliver_to_workspace_email IS NOT NULL
          AND s.deliver_to_workspace_email != ''
          AND o.deleted_at IS NULL
          AND o.autonomy_enabled = 1
        """,
        (utc_now_iso(),),
    )
    conn.commit()


def _migrate_auto_sync_enabled_backfill(cursor, conn):
    """The auto-sync toggle becomes authoritative (#3010), data only.

    From this release the agent's auto-sync loop obeys `agent_git_config.
    auto_sync_enabled` alone; the baked `GIT_SYNC_AUTO` env no longer ORs it on.
    The slice that auto-pushed on env with the DB flag at 0 — and that the DB
    can identify — is live ghost agents: creation baked the env for them but
    skipped the DB write (`and not config.ephemeral`). Set their flag so no
    ghost that auto-pushes today silently stops. Non-source-mode only: a
    tokenless ghost is always source-mode (ent#123), so `source_mode = 0`
    implies the PAT the creation predicate required. Runs once (tracked in
    schema_migrations); an owner's later OFF is then the only writer.

    Mirrored by the Alembic revision 0075_auto_sync_enabled_backfill.
    """
    cursor.execute(
        """
        UPDATE agent_git_config SET auto_sync_enabled = 1
        WHERE COALESCE(auto_sync_enabled, 0) = 0
          AND COALESCE(source_mode, 0) = 0
          AND agent_name IN (
              SELECT agent_name FROM agent_ownership
              WHERE is_ephemeral = 1 AND deleted_at IS NULL
          )
        """
    )
    conn.commit()


def _migrate_agent_sync_state_divergence(cursor, conn):
    """Add the divergence / dirt episode columns to agent_sync_state (trinity-enterprise#706).

    `diverged_since` / `dirty_since` are ISO-Z episode clocks the
    SyncHealthService sets once and clears on a return to 0; `dirty_files` is
    the porcelain change count the agent's status call already computed and
    threw away; `last_successful_push_at` is the last push that landed. All
    nullable with NO backfill: the clocks cannot be known retroactively, and
    starting them at the first post-upgrade poll is the 24 h soak before any
    divergence freeze can fire.
    """
    for column, sql_type in (
        ("diverged_since", "TEXT"),
        ("dirty_files", "INTEGER"),
        ("dirty_since", "TEXT"),
        ("last_successful_push_at", "TEXT"),
    ):
        _safe_add_column(
            cursor,
            "agent_sync_state",
            column,
            f"ALTER TABLE agent_sync_state ADD COLUMN {column} {sql_type}",
        )


def _migrate_pull_sync(cursor, conn):
    """The container's pull cycle (trinity-enterprise#703).

    * `agent_git_config.pull_sync_enabled` — the per-agent switch the agent's
      pull loop reads live each cycle (the #3010 one-writer discipline).
    * `agent_sync_state.last_pull_at / last_pull_status / behind_after_pull /
      last_pull_error / last_successful_pull_at / consecutive_pull_failures /
      consecutive_pull_skips` — the pull cycle's own outcome and health,
      persisted by the sync-health poller.

    Backfill (operator ruling 2026-09-25): on only where auto-sync is already
    on, so no agent that is not already writing to git starts rebasing its
    working tree on upgrade; everyone else is off until toggled. New `github:`
    agents get it at creation. Runs once (schema_migrations).

    Mirrored by the Alembic revision 0087_pull_sync.
    """
    _safe_add_column(
        cursor, "agent_git_config", "pull_sync_enabled",
        "ALTER TABLE agent_git_config ADD COLUMN pull_sync_enabled INTEGER DEFAULT 0",
    )
    for column, ddl in (
        ("last_pull_at", "TEXT"),
        ("last_pull_status", "TEXT"),
        ("behind_after_pull", "INTEGER"),
        ("last_pull_error", "TEXT"),
        ("last_successful_pull_at", "TEXT"),
        ("consecutive_pull_failures", "INTEGER DEFAULT 0"),
        ("consecutive_pull_skips", "INTEGER DEFAULT 0"),
    ):
        _safe_add_column(
            cursor, "agent_sync_state", column,
            f"ALTER TABLE agent_sync_state ADD COLUMN {column} {ddl}",
        )
    cursor.execute(
        "UPDATE agent_git_config SET pull_sync_enabled = 1 "
        "WHERE COALESCE(auto_sync_enabled, 0) = 1"
    )
    conn.commit()


def _migrate_skill_gate_requests_table(cursor, conn):
    """trinity-enterprise#751 — a gated-skill request frozen while its approval
    ask is open; the ask records the decision, this row the effect (exactly
    once: a status compare-and-set plus a UNIQUE `dispatched_execution_id`).
    See the DDL comment in db/schema.py.

    Idempotent. PostgreSQL half: Alembic `0088_skill_gate_requests`.
    """
    cursor.execute("PRAGMA table_info(skill_gate_requests)")
    if not cursor.fetchall():
        cursor.execute("""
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
        """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_skill_gate_requests_agent_state "
        "ON skill_gate_requests(agent_name, state)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_skill_gate_requests_requester "
        "ON skill_gate_requests(agent_name, requester_key, state)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_skill_gate_requests_state "
        "ON skill_gate_requests(state, decided_at)"
    )
    conn.commit()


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


def _migrate_proactive_consent_not_asked(cursor, conn):
    """trinity-enterprise#817 — proactive consent says "not asked" apart from "no".

    `agent_sharing.allow_proactive` was 0 by DEFAULT for every share, so "nobody
    asked this person" and "this person declined" were one value. From now on
    NULL = not asked, 0 = declined, 1 = consented, and a new share is written
    NULL. The existing 0s are moved to NULL: the default wrote 0 for everyone,
    so almost none of them was ever an answer (operator ruling 2026-10-06).

    Data only — the column and its DDL are unchanged, so no table rebuild. Who
    may be messaged is unchanged too: only 1 allows it, before and after.
    Idempotent. Mirrored by Alembic 0098_proactive_consent_not_asked.
    """
    cursor.execute("UPDATE agent_sharing SET allow_proactive = NULL WHERE allow_proactive = 0")
    conn.commit()

def _migrate_admin_email_not_username(cursor, conn):
    """#3554 — the provisioned admin has no sign-in email.

    The PostgreSQL admin seed wrote ``email = username`` ("admin"), which is
    truthy, so the first-run "Sign-in email" step never appeared. Clears the
    value where it still equals the username and is not an address (no ``@``);
    a real email, even one equal to its username, is kept. Data only.

    Idempotent. Mirrored by Alembic 0100_admin_email_not_username.
    """
    cursor.execute("PRAGMA table_info(users)")
    cols = {row[1] for row in cursor.fetchall()}
    if not {"username", "email"} <= cols:   # a pre-username schema has nothing to clear
        return
    cursor.execute(
        "UPDATE users SET email = NULL WHERE email = username AND email NOT LIKE '%@%'"
    )
    conn.commit()


def _migrate_held_gate_turns(cursor, conn):
    """trinity#3402 — a turn the skill gate stopped is never replayed to the agent.

    * ``gate_hold`` on ``public_chat_messages`` and ``enterprise_portal_messages``:
      NULL for an ordinary row; otherwise the request id, ``refused:<code>`` or
      ``named``, and every prompt read leaves the row out.
    * ``room_gate_holds``: the room messages one agent's gate stopped, per agent.
    * One backfill: a Workspace turn held before the column existed (since #3166
      its rows carry the turn's id) is marked from the gate record that names
      that turn as its origin — an exact match, never a guess from the text.
      Public-link and channel rows held before the fix carry no turn id and stay
      unmarked (a stated limit).

    Additive. Idempotent: the backfill touches unmarked rows only.
    Mirrored by Alembic 0101_held_gate_turns.
    """
    for table in ("public_chat_messages", "enterprise_portal_messages"):
        _safe_add_column(cursor, table, "gate_hold",
                         f"ALTER TABLE {table} ADD COLUMN gate_hold TEXT")
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS room_gate_holds (
            room_id TEXT NOT NULL,
            agent_name TEXT NOT NULL,
            seq INTEGER NOT NULL,
            gate_hold TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (room_id, agent_name, seq)
        )
        """
    )
    cursor.execute(HELD_PORTAL_ROWS_BACKFILL)
    conn.commit()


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


def _migrate_nevermined_delegations(cursor, conn):
    """trinity-enterprise#966 — a person funds an agent with a card mandate
    held by Nevermined.

    * ``nevermined_organization`` — the instance's one Nevermined organization
      (singleton row ``id = 'default'``): org id, environment, and the widget
      secret + agent API key in one AES-256-GCM envelope (Invariant #12).
    * ``agent_delegations`` — the delegation id a person bound to an agent. One
      active row per agent, enforced by a partial unique index; a deleted
      agent's row is kept (``agent_deleted_at``) as a financial record.

    Additive. Idempotent. Mirrored by Alembic 0102_nevermined_delegations,
    which executes the same statements (``NEVERMINED_DELEGATIONS_DDL``).
    """
    for statement in NEVERMINED_DELEGATIONS_DDL:
        cursor.execute(statement)
    conn.commit()


def _migrate_room_participant_visible_from(cursor, conn):
    """trinity-enterprise#701 — a person seated in a room reads it from their
    join point, not from the start.

    ``enterprise_room_participants.visible_from_seq``: the first message seq
    this participant may read. ``DEFAULT 0`` keeps every existing row reading
    the whole transcript, which is what it read before. Additive. Idempotent.
    Mirrored by Alembic 0114_room_participant_visible_from.
    """
    _safe_add_column(
        cursor, "enterprise_room_participants", "visible_from_seq",
        "ALTER TABLE enterprise_room_participants "
        "ADD COLUMN visible_from_seq INTEGER NOT NULL DEFAULT 0",
    )
    conn.commit()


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

def _migrate_agent_peer_skill_grants(cursor, conn):
    """abilityai/trinity-enterprise#662 — a peer may run what an agent declares;
    what an admin assigned needs a grant.

    ``agent_peer_skill_grants`` holds the per-skill grant over an edge: caller X
    may run library-assigned skill Y on target Z. Additive only. Nobody holds a
    grant on upgrade — the safe default — and the Permissions panel shows each
    edge's library skills as "not granted" until an admin opens them.

    Idempotent. Mirrored by Alembic 0099_agent_peer_skill_grants.
    """
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_peer_skill_grants (
            caller_agent TEXT NOT NULL,
            target_agent TEXT NOT NULL,
            skill_name TEXT NOT NULL,
            granted_by TEXT NOT NULL,
            granted_at TEXT NOT NULL,
            PRIMARY KEY (caller_agent, target_agent, skill_name)
        )
        """
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_peer_skill_grants_target "
        "ON agent_peer_skill_grants(target_agent)"
    )
    conn.commit()


def _migrate_supersede_queue_flood_backlog(cursor, conn):
    """#3130: collapse the flood-alert backlog to one pending alert per agent.

    Before #3130 the file seam's flood alert counted toward the depth it
    reported, and a sustained over-cap condition minted a new one every
    cooldown window — 386 of one agent's 435 queue rows. The fix stops new
    ones; this clears the ones already there, once. For each agent it keeps
    the NEWEST pending `queue-flood-` row (by `created_at`, then `id`, so the
    survivor is deterministic) and ends the rest as `cancelled`, disposed by
    the platform with reason `superseded`. Never touches an agent's own rows,
    a non-pending row, or an agent with a single flood row.

    No wake and no file write follow: these are platform-minted rows
    (`is_platform_minted`), which take no part in either. Idempotent.

    Mirrored by the Alembic revision 0089_supersede_queue_flood_backlog.
    """
    import uuid as _uuid
    from utils.helpers import utc_now_iso
    sql = SUPERSEDE_QUEUE_FLOOD_BACKLOG_SQL.replace(":now", "?").replace(":batch_id", "?")
    cursor.execute(sql, (utc_now_iso(), _uuid.uuid4().hex))
    conn.commit()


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


def _migrate_platform_alert_subjects(cursor, conn):
    """#3246 — platform alerts: one pending row per subject.

    Ordered columns → sweep → index, in ONE migration: the partial unique index
    can only be created once the sweep has collapsed the duplicates an
    installed backlog holds, so the three steps cannot be split across
    migrations without breaking the upgrade of exactly the installs this is
    for. Adds `subject TEXT` and `last_seen_at TEXT` (nullable, PRAGMA-guarded),
    runs `run_platform_alert_sweep` (the leaf's `plan_sweep` decides; see its
    docstring for the rules), then creates `uq_operator_queue_pending_subject`
    (partial, pending + subject only) and `idx_operator_queue_agent_subject`.

    No wake and no file write follow: these are platform-minted rows
    (`is_platform_minted`), which take no part in either. Idempotent.

    Mirrored by the Alembic revision 0090_platform_alert_subjects.
    """
    for column in ("subject", "last_seen_at"):
        _safe_add_column(
            cursor,
            "operator_queue",
            column,
            f"ALTER TABLE operator_queue ADD COLUMN {column} TEXT",
            log_msg=f"Adding {column} to operator_queue for platform alerts (#3246)",
        )
    conn.commit()

    def _run(sql, params, fetch=False):
        cursor.execute(sql, params)
        return cursor.fetchall() if fetch else None

    counts = run_platform_alert_sweep(_run)
    conn.commit()
    if any(counts.values()):
        logger.info("Platform-alert backlog sweep (#3246): %s", counts)

    for ddl in PLATFORM_ALERT_INDEX_DDL:
        cursor.execute(ddl)
    conn.commit()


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


def _migrate_platform_alert_responded_heal(cursor, conn):
    """#2372: platform alerts an operator acknowledged before the fix sat in
    `responded` — no agent ever acknowledges them, so they stayed for the 90-day
    floor and out of Clear All. Moves each to `acknowledged` (`acknowledged_at`
    = now), the state an operator's answer now lands in. Agents' own asks and
    non-`responded` rows are untouched. Idempotent.

    Mirrored by the Alembic revision 0093_platform_alert_responded_heal.
    """
    from utils.helpers import utc_now_iso
    cursor.execute(PLATFORM_ALERT_HEAL_SELECT_SQL)
    now = utc_now_iso()
    sql = PLATFORM_ALERT_HEAL_UPDATE_SQL.replace(":now", "?").replace(":id", "?")
    for row_id in platform_alert_heal_ids(cursor.fetchall()):
        cursor.execute(sql, (now, row_id))
    conn.commit()


def _migrate_agent_skill_gates(cursor, conn):
    """trinity-enterprise#753 — the per-agent skill gate map.

    One row per (agent, skill) that needs approval before it runs: the approver
    kind and an optional deadline. The table the dispatch check (#751) and the
    in-container hook (#752) read through ``skill_gate_service.list_skill_gates``.
    See the DDL comment in db/schema.py. Additive: no row = ungated, so every
    existing agent is unchanged on upgrade.

    Mirrored by the Alembic revision 0094_agent_skill_gates.
    """
    cursor.execute(
        """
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
        """
    )
    conn.commit()


def _migrate_a2a_caller_identity(cursor, conn):
    """abilityai/trinity-enterprise#862 — store the AAuth peer identity that
    triggered an inbound A2A execution so it is visible on the execution row.
    Additive: NULL for all existing rows. Mirrored by Alembic 0103_a2a_caller_identity."""
    _safe_add_column(
        cursor, "schedule_executions", "a2a_caller_identity",
        "ALTER TABLE schedule_executions ADD COLUMN a2a_caller_identity TEXT",
    )
    conn.commit()



def _migrate_agent_sync_state_git_stats_at(cursor, conn):
    """#4000 — `agent_sync_state.git_stats_at`: when the agent last measured
    git_dir_bytes / pack_count / loose_objects (canary RD-04 ages it). Nullable,
    no backfill: an old base image never sends it, and RD-04 falls back to
    `last_sync_at` while it is NULL. Mirrored by Alembic
    0104_agent_sync_state_git_stats_at."""
    _safe_add_column(
        cursor, "agent_sync_state", "git_stats_at",
        "ALTER TABLE agent_sync_state ADD COLUMN git_stats_at TEXT",
    )
    conn.commit()


def _migrate_agent_ownership_wake_on_ending(cursor, conn):
    """ent#1102 — per-agent wake-on-ending override (tri-state).

    Adds ``wake_on_ending INTEGER`` to ``agent_ownership``, deliberately WITHOUT
    a default: NULL means "no opinion, follow the instance default"
    (``wake_on_ending_default``, ON), 0 means "never wake me", 1 means "always".

    No backfill. ent#790's flip is the instance default, not a bulk edit of
    every row's ``operator_resume_enabled`` — rewriting owner intent in place is
    the #1945 mistake, and the resolver (``services/wake_policy.py``) already
    reads a pre-existing ``operator_resume_enabled = 1`` as an explicit opt-in.

    Mirrored by Alembic revision 0121_agent_ownership_wake_on_ending.
    """
    _safe_add_column(
        cursor,
        "agent_ownership",
        "wake_on_ending",
        "ALTER TABLE agent_ownership ADD COLUMN wake_on_ending INTEGER",
    )
    conn.commit()


def _migrate_agent_ownership_default_model(cursor, conn):
    """ent#1202 — the agent's own model for turns that name none.

    Adds ``default_model TEXT`` to ``agent_ownership``, nullable with no
    default: NULL means "no opinion", so a turn that names no model keeps
    running on the platform default exactly as before. The value is stored as
    written and checked against the model catalog on read
    (``services/agent_model_service.py``), so a stored id this instance cannot
    run is skipped by name, never passed to the CLI.

    No backfill. Mirrored by Alembic revision 0123_agent_ownership_default_model.
    """
    _safe_add_column(
        cursor,
        "agent_ownership",
        "default_model",
        "ALTER TABLE agent_ownership ADD COLUMN default_model TEXT",
    )
    conn.commit()


def _migrate_agent_memory_facts(cursor, conn):
    """trinity-enterprise#1022 (MEM-002) — retrieval memory facts.

    One row per extracted fact, scoped by ``(agent_name, user_email)`` where
    ``''`` is the agent scope shared with the owner. The partial unique index on
    the live ``text_hash`` makes a two-worker duplicate an IntegrityError the
    writer catches. Schema is also in db/schema.py for fresh installs; mirrored
    by Alembic revision 0108_agent_memory_facts for PostgreSQL.
    """
    cursor.execute("PRAGMA table_info(agent_memory_facts)")
    if not cursor.fetchall():
        cursor.execute("""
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
                recall_count INTEGER DEFAULT 0,
                last_recalled_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                deleted_at TEXT,
                deleted_by TEXT
            )
        """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_memory_facts_scope "
        "ON agent_memory_facts(agent_name, user_email, deleted_at)"
    )
    cursor.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_memory_facts_live_hash "
        "ON agent_memory_facts(agent_name, user_email, text_hash) WHERE deleted_at IS NULL"
    )
    conn.commit()
    print("Created agent_memory_facts table with indexes (trinity-enterprise#1022)")


def _migrate_agent_ownership_memory_opt_out(cursor, conn):
    """trinity-enterprise#1022 — per-agent retrieval-memory opt-out.

    Adds ``memory_opt_out INTEGER DEFAULT 0`` to ``agent_ownership``. The
    platform switch (``trinity_memory_enabled``, default off) gates globally;
    this column lets an owner keep one agent out once the platform is on.
    Mirrored by Alembic revision 0109_agent_ownership_memory_opt_out.
    """
    _safe_add_column(
        cursor,
        "agent_ownership",
        "memory_opt_out",
        "ALTER TABLE agent_ownership ADD COLUMN memory_opt_out INTEGER DEFAULT 0",
    )
    conn.commit()


def _migrate_agent_memory_provenance(cursor, conn):
    """trinity-enterprise#1022 — fact provenance: the journal and the last writer.

    ``agent_memory_fact_events`` is one append-only row per thing that happened
    to a fact or to a candidate that never became one (add / update / delete /
    none / screened / prune / recall / forget), keyed to the execution that did
    it; ``agent_memory_facts.updated_by_execution_id`` is the last run that
    rewrote or retired the row. Schema is also in db/schema.py for fresh
    installs; mirrored by Alembic revision 0110_agent_memory_provenance.
    """
    _safe_add_column(
        cursor,
        "agent_memory_facts",
        "updated_by_execution_id",
        "ALTER TABLE agent_memory_facts ADD COLUMN updated_by_execution_id TEXT",
    )
    cursor.execute("PRAGMA table_info(agent_memory_fact_events)")
    if not cursor.fetchall():
        cursor.execute("""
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
        """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_memory_fact_events_fact "
        "ON agent_memory_fact_events(agent_name, fact_id, created_at)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_memory_fact_events_execution "
        "ON agent_memory_fact_events(agent_name, execution_id)"
    )
    conn.commit()
    print("Created agent_memory_fact_events table and updated_by_execution_id (trinity-enterprise#1022)")

def _migrate_terms_acceptances_table(cursor, conn):
    """Terms of use per instance (trinity-enterprise#1107).

    One row per (person, terms version) — which text they accepted and when.
    The OSS home of the record the ent#1054 invite door kept privately; an
    optional module's own migration copies its rows across. The text itself is
    a `system_settings` row with a shipped default (`services/terms_defaults.py`),
    so no seed is needed here. Schema is also in db/schema.py for fresh installs;
    mirrored by Alembic revision 0119_terms_acceptances.

    Ruling A(1): a Workspace portal session (the emailed-code sign-in) has no
    `users` row, so `user_id` is nullable and a session row is keyed by
    (email, version) through a partial unique index — UNIQUE(user_id, version)
    alone treats two NULL user_ids as distinct. The entry shipped in no release
    before this shape, so the DDL changed in place; a development database
    that ran the earlier NOT NULL shape is rebuilt here (rows kept).
    """
    cursor.execute("PRAGMA table_info(terms_acceptances)")
    cols = {row[1]: row for row in cursor.fetchall()}
    create = """
        CREATE TABLE IF NOT EXISTS {name} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            email TEXT,
            terms_version TEXT NOT NULL,
            accepted_at TEXT NOT NULL,
            door TEXT,
            actor_ip TEXT,
            UNIQUE(user_id, terms_version)
        )
    """
    indexes = (
        "CREATE INDEX IF NOT EXISTS idx_terms_acceptances_email ON terms_acceptances(email)",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_terms_acceptances_email_version "
        "ON terms_acceptances(email, terms_version) WHERE user_id IS NULL",
    )
    if cols and cols["user_id"][3]:  # notnull: the pre-ruling shape — rebuild, rows kept
        _atomic_rebuild(
            cursor, conn, "terms_acceptances",
            create.format(name="terms_acceptances_new"),
            "INSERT INTO terms_acceptances_new (id, user_id, email, terms_version, accepted_at, door, actor_ip) "
            "SELECT id, user_id, email, terms_version, accepted_at, door, actor_ip FROM terms_acceptances",
            indexes=indexes,
        )
        print("Rebuilt terms_acceptances with a nullable user_id (trinity-enterprise#1107)")
        return
    cursor.execute(create.format(name="terms_acceptances"))
    for sql in indexes:
        cursor.execute(sql)
    conn.commit()
    print("Created terms_acceptances table (trinity-enterprise#1107)")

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


def _migrate_loop_runs_stale_duplicates(cursor, conn):
    """#4058 — close the stale `running` loop-run rows the pre-#4023 race left
    (`run_loop_runs_stale_cleanup`). On a fresh install the tables do not exist
    yet on the first pass, and there is nothing to clean. Mirrored by the
    Alembic revision 0112_loop_runs_stale_duplicates."""
    cursor.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' "
        "AND name IN ('agent_loops', 'agent_loop_runs')"
    )
    if cursor.fetchone()[0] < 2:
        return

    def _run(sql, params, fetch=False):
        cursor.execute(sql, params)
        return cursor.fetchall() if fetch else None

    from utils.helpers import utc_now_iso
    closed = run_loop_runs_stale_cleanup(_run, now_iso=utc_now_iso())
    conn.commit()
    if closed:
        logger.info("Closed %d stale loop-run row(s) as abandoned (#4058)", closed)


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


def _migrate_skill_sources_follow_bundled_pin(cursor, conn):
    """trinity-enterprise#529 — the untouched default source follows the
    platform's bundled pin. Adds the marker (`follows_bundled_pin`, set by the
    seed, cleared by an admin retarget) and the latest-follow record
    (`followed_from_ref`, `followed_at`), then backfills the marker for rows
    seeded before it existed (`SKILL_SOURCE_FOLLOW_BACKFILL_SQL`). Mirrored by
    Alembic 0107_skill_sources_follow_bundled_pin."""
    _safe_add_column(
        cursor, "skill_sources", "follows_bundled_pin",
        "ALTER TABLE skill_sources ADD COLUMN follows_bundled_pin "
        "INTEGER NOT NULL DEFAULT 0",
    )
    _safe_add_column(
        cursor, "skill_sources", "followed_from_ref",
        "ALTER TABLE skill_sources ADD COLUMN followed_from_ref TEXT",
    )
    _safe_add_column(
        cursor, "skill_sources", "followed_at",
        "ALTER TABLE skill_sources ADD COLUMN followed_at TEXT",
    )
    cursor.execute(SKILL_SOURCE_FOLLOW_BACKFILL_SQL)
    conn.commit()


def _migrate_platform_alert_subjects_resweep(cursor, conn):
    """#3254 — the #3246 upgrade sweep, run a second time. Data only.

    `platform_alert_subjects` swept the platform-alert backlog once, on the
    upgrade that carried it. The emitters #3254 moves onto the seam kept
    filing rows with no `subject` until each move landed, and the seam
    cannot see such a row: `observe` would file a second pending row beside
    it, `clear` could not end it, and the snooze could not see a person's
    ending of it. This re-runs the unchanged `run_platform_alert_sweep` over
    them: the subject's existing holder keeps the slot whatever its age
    (#3255's rule), else the newest stays; the rest end as one `superseded`
    batch. Agent-raised and gate rows, and the gitignore and problem-report
    rows (no subject, no lifetime), are never touched; a git-bloat row gets
    a lifetime only. A fresh install has no rows and plans nothing; a second
    run plans nothing. Runs at import, before any emitter starts.

    Mirrored by the Alembic revision 0111_platform_alert_resweep.
    """
    def _run(sql, params, fetch=False):
        cursor.execute(sql, params)
        return cursor.fetchall() if fetch else None

    counts = run_platform_alert_sweep(_run)
    conn.commit()
    if any(counts.values()):
        logger.info("Platform-alert backlog re-sweep (#3254): %s", counts)


def _migrate_access_requests_requester_identity(cursor, conn):
    """trinity-enterprise#737 — an access request records who asked, as the
    channel saw them: its stable user id, handle, display name, and the chat /
    thread the request came from. All nullable. Schema is also in db/schema.py
    for fresh installs; mirrored by Alembic revision
    0115_access_requests_requester_identity.
    """
    for column in ("requester_channel_id", "requester_handle", "requester_name", "requester_chat_id", "requester_thread_id"):
        _safe_add_column(cursor, "access_requests", column,
                         f"ALTER TABLE access_requests ADD COLUMN {column} TEXT")


def _migrate_channel_client_blocks(cursor, conn):
    """trinity-enterprise#21 — an owner's per-agent block on one external
    channel client, checked by the channel access gate on every message.
    Schema is also in db/schema.py for fresh installs; mirrored by Alembic
    revision 0122_channel_client_blocks.
    """
    cursor.execute("""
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
    """)


def _migrate_guardrail_events_table(cursor, conn):
    """trinity-enterprise#165 (GUARD-005) — the guardrail event store: one row
    per refusal / redaction / hook error an agent's own key reported. Schema is
    also in db/schema.py for fresh installs; mirrored by Alembic revision
    0125_guardrail_events. Additive: a new table, no existing row touched.
    """
    cursor.execute("""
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
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_guardrail_events_agent_occurred ON guardrail_events(agent_name, occurred_at)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_guardrail_events_execution ON guardrail_events(execution_id)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_guardrail_events_received ON guardrail_events(received_at)"
    )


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


def _migrate_mcp_external_access_backfill(cursor, conn):
    """ent#1101 — keep external MCP access ON for installs that already have
    users (`run_mcp_external_access_backfill`). On a fresh install the tables
    do not exist yet on the first pass; on the second pass (after init_schema)
    `users` is still empty, so nothing is written and the default (off)
    applies. Mirrored by the Alembic revision 0118_mcp_external_access_backfill.
    """
    cursor.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' "
        "AND name IN ('system_settings', 'users')"
    )
    if cursor.fetchone()[0] < 2:
        return

    def _run(sql, params, fetch=False):
        cursor.execute(sql, params)
        return cursor.fetchall() if fetch else None

    if run_mcp_external_access_backfill(_run, now_iso=utc_now_iso()):
        conn.commit()
        logger.info("Existing install: external MCP access kept on (ent#1101)")


def _migrate_public_user_memory_writes_section(cursor, conn):
    """trinity-enterprise#962 — the write history records which half of the
    memory blob a row changed: `notes` (every row before this migration) or
    `summary` (the background summarizer, now recorded). Schema is also in
    db/schema.py for fresh installs; mirrored by Alembic revision
    0120_public_user_memory_writes_section.
    """
    _safe_add_column(cursor, "public_user_memory_writes", "section",
                     "ALTER TABLE public_user_memory_writes ADD COLUMN section TEXT NOT NULL DEFAULT 'notes'")


# abilityai/trinity-enterprise#1624 — `visitor_shell` defaults off.
VISITOR_SHELL_ALERT_MARKER = "visitor_shell_alert_pending"


def visitor_shell_materialised(raw):
    """The stored guardrails text that keeps one agent's `visitor_shell`
    answer the same once a missing value reads off, or None to leave it.

    Before abilityai/trinity-enterprise#1624 a missing value read ON: no row
    value (NULL or empty text), JSON `null`, or an object without the key.
    Those get `"visitor_shell": true` written, every other key kept. An
    explicit value of any kind, JSON that is not an object, and text that is
    not JSON already read off (or as set) and are left alone. So is a value
    nested too deep to parse (RecursionError): the reader answers off for it,
    and the upgrade must not stop the backend from starting over it. Pure, so
    both tracks and the tests share it. The Alembic revision 0129 calls this
    at upgrade time, so its behaviour is frozen: change it only with a new
    migration.
    """
    import json

    if raw is None or raw == "":
        return json.dumps({"visitor_shell": True})
    try:
        config = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None
    if config is None:
        return json.dumps({"visitor_shell": True})
    if not isinstance(config, dict) or "visitor_shell" in config:
        return None
    config["visitor_shell"] = True
    return json.dumps(config)


def _visitor_shell_on(raw) -> bool:
    import json

    try:
        config = json.loads(raw) if raw else None
    except (TypeError, ValueError, RecursionError):
        return False
    return isinstance(config, dict) and config.get("visitor_shell") is True


def run_visitor_shell_default_off(run, *, now_iso: str) -> list:
    """abilityai/trinity-enterprise#1624 — every existing agent keeps the
    `visitor_shell` answer it had (`visitor_shell_materialised`), and the live,
    non-ephemeral agents that are on afterwards are recorded under
    `VISITOR_SHELL_ALERT_MARKER` (a JSON list) for the boot step that files
    one alert per agent (`services/visitor_shell_alerts.py`). Shared by both
    tracks (`run(sql, params, fetch=False)` adapts the driver, the 0118
    shape); both run it inside their migration transaction, so the rows and
    the record land together. The record is written only when absent, so a
    re-run never refills one the boot step has drained to `[]`. Returns the
    names recorded.
    """
    rows = run(
        "SELECT agent_name, guardrails_config, deleted_at, is_ephemeral FROM agent_ownership",
        {}, fetch=True,
    )
    tell = []
    for name, raw, deleted_at, is_ephemeral in rows:
        after = visitor_shell_materialised(raw)
        if after is not None:
            run(
                "UPDATE agent_ownership SET guardrails_config = :g WHERE agent_name = :n",
                {"g": after, "n": name},
            )
        if deleted_at is None and not is_ephemeral and _visitor_shell_on(after if after is not None else raw):
            tell.append(name)
    if tell and not run("SELECT 1 FROM system_settings WHERE key = :k",
                        {"k": VISITOR_SHELL_ALERT_MARKER}, fetch=True):
        import json

        run(
            "INSERT INTO system_settings (key, value, updated_at) VALUES (:k, :v, :t)",
            {"k": VISITOR_SHELL_ALERT_MARKER, "v": json.dumps(sorted(tell)), "t": now_iso},
        )
    return sorted(tell)


def _migrate_visitor_shell_default_off(cursor, conn):
    """abilityai/trinity-enterprise#1624 — `visitor_shell` reads off when it is
    not set; existing agents keep what they had (`run_visitor_shell_default_off`).
    Data only. On a fresh install the first pass meets no tables and the
    second an empty `agent_ownership`, so nothing is written. Mirrored by the
    Alembic revision 0129_visitor_shell_default_off.
    """
    cursor.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' "
        "AND name IN ('agent_ownership', 'system_settings')"
    )
    if cursor.fetchone()[0] < 2:
        return

    def _run(sql, params, fetch=False):
        cursor.execute(sql, params)
        return cursor.fetchall() if fetch else None

    told = run_visitor_shell_default_off(_run, now_iso=utc_now_iso())
    conn.commit()
    if told:
        logger.info("visitor_shell kept on for %d existing agent(s); one alert each at boot (abilityai/trinity-enterprise#1624)",
                    len(told))


MIGRATIONS = [
    ("agent_sharing", _migrate_agent_sharing_table),
    ("schedule_executions_observability", _migrate_schedule_executions_observability),
    ("mcp_api_keys_agent_scope", _migrate_mcp_api_keys_agent_scope),
    ("agent_ownership_system_flag", _migrate_agent_ownership_system_flag),
    ("agent_ownership_platform_key", _migrate_agent_ownership_platform_key),
    ("agent_git_config_source_branch", _migrate_agent_git_config_source_branch),
    ("agent_ownership_autonomy", _migrate_agent_ownership_autonomy),
    ("agent_ownership_resource_limits", _migrate_agent_ownership_resource_limits),
    ("agent_skills", _migrate_agent_skills_table),
    ("agent_ownership_full_capabilities", _migrate_agent_ownership_full_capabilities),
    ("agent_ownership_read_only_mode", _migrate_agent_ownership_read_only_mode),
    ("agent_schedules_execution_config", _migrate_agent_schedules_execution_config),
    ("agent_notifications", _migrate_agent_notifications_table),
    ("execution_origin_tracking", _migrate_execution_origin_tracking),
    ("execution_session_tracking", _migrate_execution_session_tracking),
    ("subscription_credentials", _migrate_subscription_credentials_table),
    ("agent_ownership_subscription_id", _migrate_agent_ownership_subscription_id),
    ("agent_dashboard_values", _migrate_agent_dashboard_values_table),
    ("setup_completed_backfill", _migrate_setup_completed_backfill),
    ("slack_integration_tables", _migrate_slack_integration_tables),
    ("agent_ownership_parallel_capacity", _migrate_agent_ownership_parallel_capacity),
    ("schedule_model_selection", _migrate_schedule_model_selection),
    ("nevermined_tables", _migrate_nevermined_tables),
    ("agent_avatar_columns", _migrate_agent_avatar_columns),
    ("operator_queue_table", _migrate_operator_queue_table),
    ("agent_ownership_default_avatar", _migrate_agent_ownership_default_avatar),
    ("agent_ownership_execution_timeout", _migrate_agent_ownership_execution_timeout),
    ("public_user_memory_table", _migrate_public_user_memory_table),
    ("subscription_rate_limit_tracking", _migrate_subscription_rate_limit_tracking),
    ("chat_messages_source_column", _migrate_chat_messages_source_column),
    ("agent_ownership_voice_prompt", _migrate_agent_ownership_voice_prompt),
    ("slack_channel_agents", _migrate_slack_channel_agents),
    ("execution_fan_out_id", _migrate_execution_fan_out_id),
    ("telegram_bindings", _migrate_telegram_bindings),
    ("subscription_usage_tracking", _migrate_subscription_usage_tracking),
    ("telegram_group_configs", _migrate_telegram_group_configs),
    ("access_control", _migrate_access_control),
    ("public_link_require_email_unified", _migrate_public_link_require_email_unified),
    ("email_whitelist_default_role", _migrate_email_whitelist_default_role),
    ("backlog_support", _migrate_backlog_support),
    ("scheduler_retry_support", _migrate_scheduler_retry_support),
    ("validation_support", _migrate_validation_support),
    ("audit_log_table", _migrate_audit_log_table),
    ("group_auth_mode", _migrate_group_auth_mode),
    ("agent_ownership_guardrails", _migrate_agent_ownership_guardrails),
    ("agent_git_config_pat", _migrate_agent_git_config_pat),
    ("proactive_messaging", _migrate_proactive_messaging),
    ("agent_git_config_branch_ownership", _migrate_agent_git_config_branch_ownership),
    ("sync_health", _migrate_sync_health),
    ("whatsapp_bindings", _migrate_whatsapp_bindings),
    ("agent_schedules_webhook", _migrate_agent_schedules_webhook),
    ("agent_schedules_webhook_auth", _migrate_agent_schedules_webhook_auth),
    ("agent_shared_files", _migrate_agent_shared_files),
    ("agent_sessions_tables", _migrate_agent_sessions_tables),
    ("session_compact_events", _migrate_session_compact_events),
    ("public_links_type", _migrate_public_links_type),
    ("slack_bot_token_encryption", _migrate_slack_bot_token_encryption),
    ("canary_violations_table", _migrate_canary_violations_table),
    ("execution_retention_index", _migrate_execution_retention_index),
    ("default_execution_timeout_to_3600", _migrate_default_execution_timeout_to_3600),
    ("fix_retention_index_status_values", _migrate_fix_retention_index_status_values),
    ("agent_ownership_soft_delete", _migrate_agent_ownership_soft_delete),
    ("execution_retry_count", _migrate_execution_retry_count),
    ("agent_schedules_soft_delete", _migrate_agent_schedules_soft_delete),
    # #913 — must come AFTER default_execution_timeout_to_3600 so we null out
    # both 900 (legacy) and 3600 (post-#665 rewrite) in one pass.
    ("null_legacy_schedule_timeouts", _migrate_null_legacy_schedule_timeouts),
    ("idempotency_keys_table", _migrate_idempotency_keys_table),
    ("agent_loops_tables", _migrate_agent_loops_tables),
    ("users_suspended_at", _migrate_users_suspended_at),
    ("agent_ownership_circuit_breaker", _migrate_agent_ownership_circuit_breaker),
    ("voip_tables", _migrate_voip_tables),
    ("operator_queue_cleared_at", _migrate_operator_queue_cleared_at),
    ("activities_created_index", _migrate_activities_created_index),
    ("agent_compatibility_results_table", _migrate_agent_compatibility_results_table),
    ("agent_ownership_voice_name", _migrate_agent_ownership_voice_name),
    ("agent_loops_max_duration", _migrate_agent_loops_max_duration),
    ("agent_reports_table", _migrate_agent_reports_table),
    ("agent_loops_no_progress", _migrate_agent_loops_no_progress),
    ("agent_loops_max_cost", _migrate_agent_loops_max_cost),
    ("agent_ownership_public_channel_model", _migrate_agent_ownership_public_channel_model),
    ("agent_ownership_mcp_exposed", _migrate_agent_ownership_mcp_exposed),
    ("agent_ownership_tts_voice", _migrate_agent_ownership_tts_voice),
    ("agent_ownership_public_channel_prompt", _migrate_agent_ownership_public_channel_prompt),
    ("public_chat_messages_sender", _migrate_public_chat_messages_sender),
    ("enterprise_connectors_table", _migrate_enterprise_connectors_table),
    ("agent_ownership_ephemeral", _migrate_agent_ownership_ephemeral),
    ("agent_ownership_tts_channel_flags", _migrate_agent_ownership_tts_channel_flags),
    ("schedule_executions_source_channel", _migrate_schedule_executions_source_channel),
    ("agent_sync_state_git_dir_bytes", _migrate_agent_sync_state_git_dir_bytes),
    ("schedule_executions_pull_claim_lease", _migrate_schedule_executions_pull_claim_lease),
    ("schedule_executions_redelivery_count", _migrate_schedule_executions_redelivery_count),
    ("agent_loops_failure_policy", _migrate_agent_loops_failure_policy),
    ("agent_loops_terminal_driven", _migrate_agent_loops_terminal_driven),
    ("execution_fan_out_task_id", _migrate_execution_fan_out_task_id),
    ("agent_sync_state_gc_signals", _migrate_agent_sync_state_gc_signals),
    ("agent_ownership_volume_base_name", _migrate_agent_ownership_volume_base_name),
    ("agent_ownership_display_label", _migrate_agent_ownership_display_label),
    ("operator_queue_request_id", _migrate_operator_queue_request_id),
    ("users_github_pat", _migrate_users_github_pat),
    ("agent_reminders_table", _migrate_agent_reminders_table),
    ("slack_channel_allow_proactive", _migrate_slack_channel_allow_proactive),
    ("product_events_table", _migrate_product_events_table),
    ("channel_report_back_columns", _migrate_channel_report_back_columns),
    ("telegram_progress_indicator", _migrate_telegram_progress_indicator),
    ("agent_evaluations_table", _migrate_agent_evaluations_table),
    ("skill_sources_table", _migrate_skill_sources_table),
    ("agent_ownership_a2a_exposed", _migrate_agent_ownership_a2a_exposed),
    ("client_portal_tables_to_oss", _migrate_client_portal_tables_to_oss),
    ("portal_session_resume", _migrate_portal_session_resume),
    ("portal_chat_state", _migrate_portal_chat_state),
    ("operator_queue_addressed_to", _migrate_operator_queue_addressed_to),
    ("rate_limit_events_failure_kind", _migrate_rate_limit_events_failure_kind),
    ("secret_settings_encryption", _migrate_secret_settings_encryption),
    ("agent_ownership_operator_resume", _migrate_agent_ownership_operator_resume),
    ("subscription_headroom_history_table", _migrate_subscription_headroom_history_table),
    ("shared_sessions_tables_to_oss", _migrate_shared_sessions_tables_to_oss),
    ("report_audience", _migrate_report_audience),
    ("channel_report_client", _migrate_channel_report_client),
    ("workspace_ratings", _migrate_workspace_ratings),
    ("execution_turn_integrity", _migrate_execution_turn_integrity),
    ("agent_canvases_table", _migrate_agent_canvases_table),
    ("portal_session_title_source", _migrate_portal_session_title_source),
    ("user_ui_preferences_table", _migrate_user_ui_preferences_table),
    ("agent_canvases_template", _migrate_agent_canvases_template),
    ("agent_canvases_pinned", _migrate_agent_canvases_pinned),
    ("agent_canvas_shares_table", _migrate_agent_canvas_shares_table),
    ("execution_open_canvas", _migrate_execution_open_canvas),
    ("portal_session_main_chat", _migrate_portal_session_main_chat),
    ("schedule_workspace_delivery", _migrate_schedule_workspace_delivery),
    ("portal_messages_voice_source", _migrate_portal_messages_voice_source),
    ("portal_file_dismissals_table", _migrate_portal_file_dismissals_table),
    ("executions_started_at_index", _migrate_executions_started_at_index),
    ("agent_skills_delivery_status", _migrate_agent_skills_delivery_status),
    ("public_user_memory_writes_table", _migrate_public_user_memory_writes_table),
    ("agent_role_readiness_table", _migrate_agent_role_readiness_table),
    ("agent_shared_files_audience", _migrate_agent_shared_files_audience),
    ("metric_definitions_table", _migrate_metric_definitions_table),
    ("metric_points_table", _migrate_metric_points_table),
    ("seat_decisions_table", _migrate_seat_decisions_table),
    ("agent_capability_grants", _migrate_agent_capability_grants),
    ("operator_queue_sync_state", _migrate_operator_queue_sync_state),
    ("role_readiness_rollout_seed", _migrate_role_readiness_rollout_seed),
    ("auto_sync_enabled_backfill", _migrate_auto_sync_enabled_backfill),
    ("operator_queue_ask_object", _migrate_operator_queue_ask_object),
    ("execution_chain_depth", _migrate_execution_chain_depth),
    ("workspace_suggestion_feedback_table", _migrate_workspace_suggestion_feedback_table),
    ("telegram_group_context", _migrate_telegram_group_context),
    ("agent_skill_sets", _migrate_agent_skill_sets),
    ("portal_messages_unread_index", _migrate_portal_messages_unread_index),
    ("agent_sync_state_divergence", _migrate_agent_sync_state_divergence),
    ("execution_conversation_key", _migrate_execution_conversation_key),
    ("loop_chain_depth", _migrate_loop_chain_depth),
    ("ent720_email_identity", _migrate_ent720_email_identity),
    ("metric_points_restatement", _migrate_metric_points_restatement),
    ("pull_sync", _migrate_pull_sync),
    ("skill_gate_requests_table", _migrate_skill_gate_requests_table),
    ("supersede_queue_flood_backlog", _migrate_supersede_queue_flood_backlog),
    ("platform_alert_subjects", _migrate_platform_alert_subjects),
    ("chat_session_claude_id", _migrate_chat_session_claude_id),
    ("portal_messages_attachments", _migrate_portal_messages_attachments),
    ("platform_alert_responded_heal", _migrate_platform_alert_responded_heal),
    ("agent_skill_gates", _migrate_agent_skill_gates),
    ("portal_messages_execution_id", _migrate_portal_messages_execution_id),
    ("a2a_internal_scope", _migrate_a2a_internal_scope),
    ("operator_queue_replace", _migrate_operator_queue_replace),
    ("proactive_consent_not_asked", _migrate_proactive_consent_not_asked),
    ("agent_peer_skill_grants", _migrate_agent_peer_skill_grants),
    ("admin_email_not_username", _migrate_admin_email_not_username),
    ("held_gate_turns", _migrate_held_gate_turns),
    ("nevermined_delegations", _migrate_nevermined_delegations),
    ("a2a_caller_identity", _migrate_a2a_caller_identity),
    ("agent_sync_state_git_stats_at", _migrate_agent_sync_state_git_stats_at),
    ("idempotency_claim_token", _migrate_idempotency_claim_token),
    ("execution_chat_session_id", _migrate_execution_chat_session_id),
    ("skill_sources_follow_bundled_pin", _migrate_skill_sources_follow_bundled_pin),
    ("agent_memory_facts", _migrate_agent_memory_facts),
    ("agent_ownership_memory_opt_out", _migrate_agent_ownership_memory_opt_out),
    ("agent_memory_provenance", _migrate_agent_memory_provenance),
    ("platform_alert_subjects_resweep", _migrate_platform_alert_subjects_resweep),
    ("loop_runs_stale_duplicates", _migrate_loop_runs_stale_duplicates),
    ("seat_ask_class_state_table", _migrate_seat_ask_class_state_table),
    ("room_participant_visible_from", _migrate_room_participant_visible_from),
    ("access_requests_requester_identity", _migrate_access_requests_requester_identity),
    ("operator_resume_default_on", _migrate_operator_resume_default_on),
    ("operator_queue_wake_state", _migrate_operator_queue_wake_state),
    ("mcp_external_access_backfill", _migrate_mcp_external_access_backfill),
    ("terms_acceptances_table", _migrate_terms_acceptances_table),
    ("public_user_memory_writes_section", _migrate_public_user_memory_writes_section),
    ("agent_ownership_wake_on_ending", _migrate_agent_ownership_wake_on_ending),
    ("channel_client_blocks", _migrate_channel_client_blocks),
    ("agent_ownership_default_model", _migrate_agent_ownership_default_model),
    ("execution_continues_execution_id", _migrate_execution_continues_execution_id),
    ("guardrail_events_table", _migrate_guardrail_events_table),
    ("schedule_email_results", _migrate_schedule_email_results),
    ("operator_queue_raise_history", _migrate_operator_queue_raise_history),
    ("execution_source_matched_user", _migrate_execution_source_matched_user),
    ("visitor_shell_default_off", _migrate_visitor_shell_default_off),
]
