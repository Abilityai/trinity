"""
SQLite persistence layer for Trinity platform.

This module provides the DatabaseManager class - a facade for all database operations.
The actual implementations are organized in submodules under db/:
- db/migrations.py: Schema migrations
- db/schema.py: Table and index definitions
- db/users.py: User management
- db/agents.py: Agent ownership and sharing
- db/mcp_keys.py: MCP API key management
- db/schedules.py: Schedule and execution management
- db/chat.py: Chat session and message persistence
- db/activities.py: Activity stream logging

For backward compatibility, all models and the global `db` instance are
re-exported from this module.

Redis is still used for:
- Credential secrets (fast access)
- OAuth state (ephemeral, TTL-based)
- Sessions/cache
"""

import os
import secrets
from datetime import datetime
from pathlib import Path
from typing import List, Optional

# Re-export models for backward compatibility
from db_models import (
    UserCreate,
    User,
    SessionMessageInsert,
    AgentShare,
    AgentOperatorAccess,
    AgentShareRequest,
    McpApiKeyCreate,
    McpApiKey,
    McpApiKeyWithSecret,
    ScheduleCreate,
    Schedule,
    ScheduleExecution,
    AgentGitConfig,
    GitSyncResult,
    ChatSession,
    ChatMessage,
    AgentPermission,
    SharedFolderConfig,
    SharedFolderMount,
    SystemSetting,
    SystemSettingUpdate,
    # Public Agent Links (Phase 12.2)
    PublicLinkCreate,
    PublicLink,
    PublicLinkUpdate,
    PublicLinkWithUrl,
    PublicLinkInfo,
    VerificationRequest,
    VerificationConfirm,
    VerificationResponse,
    PublicChatRequest,
    PublicChatResponse,
    # Public Chat Persistence (Phase 12.2.5)
    PublicChatSession,
    PublicChatMessage,
    # Email Authentication (Phase 12.4)
    EmailWhitelistAdd,
    EmailLoginRequest,
    EmailLoginVerify,
    EmailLoginHandoff,
    EmailLoginResponse,
    # Agent Notifications (NOTIF-001)
    NotificationCreate,
    Notification,
    NotificationList,
    NotificationAcknowledge,
    # Subscription Credential Models (SUB-001)
    SubscriptionCredentialCreate,
    SubscriptionCredential,
    SubscriptionWithAgents,
    AgentAuthStatus,
    # Agent Event Subscriptions (EVT-001)
    EventSubscriptionCreate,
    EventSubscriptionUpdate,
    EventSubscription,
    EventSubscriptionList,
    AgentEvent,
    AgentEventList,
    # Monitoring Models (MON-001)
    AgentHealthStatus,
    DockerHealthCheck,
    NetworkHealthCheck,
    BusinessHealthCheck,
    AgentHealthDetail,
    AgentHealthSummary,
    FleetHealthSummary,
    FleetHealthStatus,
    MonitoringConfig,
)

# Re-export connection utilities
from db.connection import get_db_connection, DB_PATH
from utils.helpers import utc_now_iso
# #2381: the shared "is this install provisioned?" policy. Stdlib-only leaf, so
# it is safe at import time here; `routers/setup.py` reads the same two rules.
from utils.admin_identity import admin_username, admin_counts_as_set_up, is_usable_password_hash

# Import schema and migration utilities
from db.migrations import run_all_migrations
from db.schema import init_schema

# Import operation classes
from db.users import UserOperations
from db.agents import AgentOperations
from db.write_params import ChatMessageFields, ExecutionResult, ExecutionSource, TaskExecutionFields
from db.mcp_keys import McpKeyOperations
from db.schedules import ScheduleOperations
from db.chat import ChatOperations
from db.sessions import SessionOperations
from db.activities import ActivityOperations
from db.reports import ReportOperations
from db.canvas import CanvasOperations
from db.canvas_shares import CanvasShareOperations
from db.skill_gate_requests import SkillGateRequestOperations
from db.user_preferences import UserPreferenceOperations
from db.product_events import ProductEventOperations
from db.evaluations import EvaluationOperations
from db.reminders import RemindersOperations
from db.connector import ConnectorOperations
from db.permissions import PermissionOperations
from db.shared_folders import SharedFolderOperations
from db.agent_shared_files import AgentSharedFilesOperations
from db.settings import SettingsOperations
from db.public_links import PublicLinkOperations
from db.memory_facts import MemoryFactOperations  # trinity-enterprise#1022 retrieval memory
from db.email_auth import EmailAuthOperations
from db.skills import SkillsOperations
from db.skill_sets import SkillSetsOperations
from db.role_readiness import RoleReadinessOperations
from db.capability_grants import CapabilityGrantOperations
from db.peer_skill_grants import PeerSkillGrantOperations
from db.skill_gates import SkillGateOperations
from db.seat_decisions import SeatDecisionOperations
from db.seat_ask_class_state import SeatAskClassStateOperations
from db.skill_sources import SkillSourcesOperations
from db.public_chat import PublicChatOperations, SessionIdentifierInUseError
from db.tags import TagOperations
from db.system_views import SystemViewOperations
from db.notifications import NotificationOperations
from db.subscriptions import SubscriptionOperations
from db.monitoring import MonitoringOperations
from db.dashboard_history import DashboardHistoryOperations
from db.slack import SlackOperations
from db.slack_channels import SlackChannelOperations
from db.nevermined import NeverminedOperations
from db.nevermined_delegation import NeverminedDelegationOperations
from db.operator_queue import OperatorQueueOperations
from db.queue_mentions import QueueMentionOperations
from db.event_subscriptions import EventSubscriptionOperations
from db.telegram_channels import TelegramChannelOperations
from db.whatsapp_channels import WhatsAppChannelOperations
from db.voip import VoipOperations
from db.access_requests import AccessRequestOperations
from db.channel_client_blocks import ChannelClientBlockOperations
from db.audit import PlatformAuditOperations
from db.canary import CanaryOperations
from db.compatibility import CompatibilityOperations
from db.metric_definitions import MetricDefinitionOperations
from db.metric_points import MetricPointOperations
from db.guardrail_events import GuardrailEventOperations
from db.sync_state import SyncStateOperations
from db.terms import TermsOperations  # trinity-enterprise#1107 terms acceptances
from db.idempotency import IdempotencyOperations
from db.loops import LoopOperations


def init_database():
    """Initialize the SQLite database with all required tables.

    1. Creates database directory if needed
    2. Runs all migrations (idempotent)
    3. Creates schema (tables and indexes)
    4. Ensures admin user exists
    """
    # PostgreSQL path (#300/#1183): schema is owned by Alembic — a fresh DB is
    # built by `alembic upgrade head` (the baseline revision reuses the same
    # head DDL that init_schema_postgres emitted), and an existing DB is
    # migrated in place. The sqlite-only PRAGMA migrations below are skipped;
    # SQLite keeps the legacy bespoke path (the two coexist during the Postgres
    # transition).
    from db.engine import is_sqlite
    if not is_sqlite():
        from db.alembic_runner import upgrade_to_head
        upgrade_to_head()
        # #1638: seed BEFORE _ensure_admin_user_engine — see the sqlite path.
        _seed_fresh_install_retention_engine()
        # #2085: give every OTHER retention window an explicit row too, at the
        # value already in force. MUST follow the line above — both use
        # insert-or-ignore, so the first writer wins and the reverse order
        # would overwrite the #1039 community floor with the wide defaults.
        _seed_retention_windows_engine()
        # ent#237: same fresh-install window, same ordering requirement.
        _seed_fresh_install_skill_source_engine()
        _ensure_admin_user_engine()
        # #2381: make `setup_completed` honest about the admin that now exists.
        # MUST follow the line above — asking before the admin is provisioned is
        # the entire bug (the SQLite `setup_completed_backfill` migration asks
        # during `run_all_migrations`, while `users` is still empty, then records
        # itself as applied and never asks again). PostgreSQL had NO writer for
        # this key at all: no Alembic revision touches it.
        _mark_setup_completed_if_provisioned_engine()
        # #2380: record install provenance. No ordering requirement —
        # it needs only `system_settings`; placed last so none is implied.
        _record_install_source_engine()
        return

    # #4175: before mkdir and connect, so a refused boot creates nothing.
    from db.engine import refuse_sqlite_backend
    refuse_sqlite_backend()

    db_path = Path(DB_PATH)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # Hold the cross-process lock across BOTH migration passes AND init_schema
    # (#1160): init_schema's CREATE TABLE IF NOT EXISTS could otherwise race a
    # concurrent worker mid-rebuild and recreate an empty table over its data.
    from db.migration_lock import migration_lock
    with migration_lock(DB_PATH):
        with get_db_connection() as conn:
            cursor = conn.cursor()

            # #2216: pre-migration safety copy (SQLite arm, BKUP-012). Runs
            # INSIDE the lock window and BEFORE the first migration pass —
            # a pending schema migration is the one moment the platform knows
            # is risky. Fail-open by contract: any failure logs + returns and
            # boot proceeds so this can never crash-loop startup; on a corrupt
            # DB the run_all_migrations below still raises the exact incident
            # fingerprint (pinned by test_2216_boot_pre_migration_backup.py).
            from db.backup_primitives import maybe_backup_before_migrations
            maybe_backup_before_migrations(cursor, conn, db_path=DB_PATH)

            # Run migrations first (upgrade existing DB; skips if tables don't exist yet)
            run_all_migrations(cursor, conn)

            # Create schema (tables and indexes)
            init_schema(cursor, conn)

            # Second pass: record any migrations skipped on fresh install. On first
            # startup the target tables don't exist yet so those migrations are
            # skipped-but-not-recorded. init_schema has now created them with the
            # correct current schema, so re-running is a no-op — but it records
            # them, keeping the health check accurate.
            run_all_migrations(cursor, conn)

            # #1638: apply the #1039 community retention floor to a fresh DB.
            # MUST run after init_schema (system_settings/users must exist) and
            # BEFORE _ensure_admin_user (which makes `users` non-empty and so
            # would make this install look pre-existing).
            _seed_fresh_install_retention(cursor, conn)

            # #2085: give every OTHER retention window an explicit row too, at
            # the value already in force, so no install resolves a retention
            # window from the image. MUST follow the line above — both use
            # INSERT OR IGNORE, so the first writer wins and the reverse order
            # would overwrite the #1039 community floor with the wide defaults.
            # Unlike the seed above this is NOT fresh-install-only.
            _seed_retention_windows(cursor, conn)

            # ent#237: seed the bundled community skills source. Same
            # fresh-install window and the same must-precede-_ensure_admin_user
            # ordering, since that is what makes `users` non-empty.
            _seed_fresh_install_skill_source(cursor, conn)

            # Create default admin user if not exists
            _ensure_admin_user(cursor, conn)

            # #2381: make `setup_completed` honest about the admin that now
            # exists. MUST follow the line above — asking before the admin is
            # provisioned is the entire bug. The `setup_completed_backfill`
            # migration asks the same question inside `run_all_migrations`
            # above, while `users` is still empty on a fresh install, finds
            # nothing, and is then RECORDED as applied so it never asks again.
            _mark_setup_completed_if_provisioned(cursor, conn)

            # #2380: record install provenance. No ordering requirement —
            # it needs only `system_settings`; placed last so none is implied.
            _record_install_source(cursor, conn)


_INSTALL_SOURCE_RECORDED_NOTE = (
    "[#2380] Install provenance recorded: install_source=%s (from "
    "TRINITY_INSTALL_SOURCE). This is written once and never overwritten."
)
_INSTALL_SOURCE_INVALID_NOTE = (
    "WARNING: [#2380] TRINITY_INSTALL_SOURCE=%r is not a recognised install "
    "source; nothing recorded and provenance reads as 'unknown'. Valid values: "
    "%s"
)
_INSTALL_SOURCE_CONFLICT_NOTE = (
    "WARNING: [#2380] TRINITY_INSTALL_SOURCE=%s but this install is already "
    "recorded as %s; keeping the recorded value (provenance is written once)."
)
_INSTALL_SOURCE_SKIPPED_NOTE = (
    "WARNING: [#2380] install provenance not recorded (%s); provenance reads "
    "as 'unknown' and the marketplace hardening guide stays hidden"
)


_FRESH_INSTALL_SEED_NOTE = (
    "[#1638] Fresh install: seeded community retention floor "
    "(%s). Existing installs keep the wider code defaults."
)


def _is_fresh_install_sqlite(cursor) -> bool:
    """True when this DB has never been set up (#1638).

    `users` is empty for exactly one moment in a database's life: after
    `init_schema` creates the table and before `_ensure_admin_user` populates
    it. Any row means the install predates this boot and owns data whose
    retention we must not narrow. Deliberately NOT a timestamp comparison — a
    row count is dialect-portable and needs no release-date constant.
    """
    cursor.execute("SELECT 1 FROM users LIMIT 1")
    return cursor.fetchone() is None


def _seed_fresh_install_retention(cursor, conn):
    """Apply the #1039 community retention floor to a fresh install (#1638).

    The floor reaches new installs by writing explicit `system_settings` rows
    here — NOT by lowering `OPS_SETTINGS_DEFAULTS`, which is read at prune time
    and would retroactively destroy existing installs' data (#1638).

    Fails SAFE and never raises: if this is skipped or errors, the install
    simply has no rows and falls back to the wide code defaults, keeping more
    data than intended. A failed *seed* must never brick boot — `init_database`
    runs at import, so raising here would crash-loop the backend permanently.
    """
    # config, not services.settings_service: that module imports `db` from this
    # one, and this runs at import time (#1638 circular-import trap).
    from config import COMMUNITY_FRESH_INSTALL_SEED

    try:
        if not _is_fresh_install_sqlite(cursor):
            return
        now = utc_now_iso()
        for key, value in COMMUNITY_FRESH_INSTALL_SEED.items():
            # OR IGNORE: idempotent under a re-run (both migration locks fail
            # open, so two workers can race this) and never clobbers a value an
            # operator set.
            cursor.execute(
                "INSERT OR IGNORE INTO system_settings (key, value, updated_at) "
                "VALUES (?, ?, ?)",
                (key, value, now),
            )
        conn.commit()
        print(_FRESH_INSTALL_SEED_NOTE % ", ".join(
            f"{k}={v}d" for k, v in sorted(COMMUNITY_FRESH_INSTALL_SEED.items())
        ))
    except Exception as e:
        print(f"WARNING: [#1638] retention seed skipped ({e}); "
              f"install keeps the default (wider) retention windows")


_RETENTION_WINDOW_SEED_NOTE = (
    "[#2085] Seeded %d retention window(s) with the value already in force "
    "(%s). This install no longer resolves a retention window from the image."
)


def _retention_window_seed_values():
    """The (key, value) pairs to write: every retention window, at the value the
    prune already uses for an install with no row (#2085).

    Sourced from `RETENTION_OPS_KEYS` rather than a second hand-written list, so
    a window added later (ent#433 added two, #2216 a third) is covered on the
    day it ships instead of quietly inheriting the image default forever.
    """
    # config, NOT services.settings_service: that module imports `db` from this
    # one and this runs at import time, so importing it here raises ImportError
    # — which this seed's fail-safe contract then SWALLOWS, leaving the feature
    # silently dead on every boot. Verified empirically before the move; the
    # same #1638 circular-import trap, one seed later.
    from config import (ENV_BACKED_OPS_KEYS, OPS_SETTINGS_DEFAULTS,
                        RETENTION_OPS_KEYS, env_ops_value)

    pairs = []
    for key in RETENTION_OPS_KEYS:
        if key not in OPS_SETTINGS_DEFAULTS:
            continue
        # An env-backed window whose variable is SET is skipped on purpose
        # (trinity-enterprise#478): seeding it would freeze the environment's
        # value into a row and quietly end the environment's authority, so a
        # later `METRICS_RETENTION_DAYS` change would be ignored with nothing
        # to explain why. Env stays a live fallback; a `PUT /ops/config` row
        # still wins over it, which is the only precedence anyone documented.
        if key in ENV_BACKED_OPS_KEYS and env_ops_value(key) is not None:
            continue
        pairs.append((key, OPS_SETTINGS_DEFAULTS[key]))
    return pairs


def _seed_retention_windows(cursor, conn):
    """Write an explicit `system_settings` row for every retention window that
    has none — the half of #1638 that #1645 left undone (#2085).

    #1645 applies the #1039 community floor by seeding rows on FRESH installs
    only. Every install that has ever upgraded rather than been created fresh
    therefore has no rows, and `cleanup_service` resolves its windows at prune
    time from `OPS_SETTINGS_DEFAULTS` — a dict that ships inside the backend
    image and is replaced on every rebuild. The only thing standing between a
    future edit to that dict and the #1638 failure mode (a silent hard-DELETE
    of existing data ~seconds after the next boot, green /health, no error) is
    a code comment.

    Three properties make this cheap and safe:

    * BEHAVIOURALLY INERT. It writes the number already in force, so nothing
      prunes differently the day it runs.
    * ORDERING IS LOAD-BEARING. Must run AFTER `_seed_fresh_install_retention`.
      Both use INSERT OR IGNORE, so the first writer wins: reversed, a fresh
      install would get the wide defaults instead of the #1039 floor and the
      community floor would be silently deleted by the change meant to protect
      retention. Pinned by tests/unit/test_2085_retention_seed_existing_installs.py.
    * NEVER CLOBBERS. OR IGNORE leaves an operator's explicit value alone, and
      makes the seed idempotent under the racing workers both migration locks
      permit (they fail open).

    Stated tradeoff (#2085): a seeded install stops inheriting later changes to
    the code default in EITHER direction, so widening a window for existing
    installs becomes a deliberate migration. That is the intended consequence —
    retention becomes explicit per-install config rather than an implicit
    inheritance from whatever image happens to be running.

    Fails SAFE and never raises: `init_database` runs at import, so raising here
    is a permanent boot crash-loop rather than a failed request. A skip leaves
    the install exactly where it is today — resolving from the wide code
    defaults.
    """
    try:
        pairs = _retention_window_seed_values()
        now = utc_now_iso()
        seeded = []
        for key, value in pairs:
            cursor.execute(
                "INSERT OR IGNORE INTO system_settings (key, value, updated_at) "
                "VALUES (?, ?, ?)",
                (key, value, now),
            )
            if cursor.rowcount:
                seeded.append(f"{key}={value}")
        conn.commit()
        if seeded:
            print(_RETENTION_WINDOW_SEED_NOTE % (len(seeded), ", ".join(sorted(seeded))))
    except Exception as e:
        print(f"WARNING: [#2085] retention window seed skipped ({e}); "
              f"install keeps resolving unset windows from the code defaults")


_DEFAULT_SOURCE_SEED_NOTE = (
    "[ent#237] Fresh install: seeded default skills source %s @ %s "
    "(admin can disable or remove it in Settings)."
)


def _default_skill_source_values():
    """The seed row, or None when seeding is disabled/misconfigured."""
    from config import (
        BUNDLED_SKILL_SOURCE_URL,
        DEFAULT_SKILL_SOURCE_NAME,
        DEFAULT_SKILL_SOURCE_REF,
        DEFAULT_SKILL_SOURCE_URL,
    )
    from db.skill_sources import DEFAULT_SOURCE_PRIORITY, SEED_CREATED_BY

    url = (DEFAULT_SKILL_SOURCE_URL or "").strip()
    ref = (DEFAULT_SKILL_SOURCE_REF or "").strip()
    if not url or not ref:
        return None
    return {
        "id": "src_" + secrets.token_hex(8),
        "name": DEFAULT_SKILL_SOURCE_NAME,
        "url": url,
        "ref": ref,
        # AC#5: the community catalog is TAG-pinned, never branch-tracking.
        "ref_type": "tag",
        "is_default": 1,
        "enabled": 1,
        "priority": DEFAULT_SOURCE_PRIORITY,
        "last_sync_status": "never",
        "created_by": SEED_CREATED_BY,
        # trinity-enterprise#529: the built-in catalog follows the platform's
        # pin on upgrade; a seed pointed at a fork does not.
        "follows_bundled_pin": 1 if url == BUNDLED_SKILL_SOURCE_URL else 0,
    }


def _seed_fresh_install_skill_source(cursor, conn):
    """Seed the bundled community skills source on a fresh install (ent#237 AC#3).

    Fresh-install ONLY, for the reason spelled out in config: an existing
    install must not silently acquire a source it never chose, and a deleted or
    disabled source must stay that way across restarts — which a read-time code
    default could not honour.

    Priority is DEFAULT_SOURCE_PRIORITY (the highest number = lowest
    precedence), so any custom source the operator adds later wins a name
    collision without them having to reorder anything (AC#4).

    Same fail-safe contract as the retention seed: never raises. `init_database`
    runs at import, so raising here would crash-loop boot; a skipped seed just
    means an empty library, which is the pre-ent#237 status quo.
    """
    try:
        if not _is_fresh_install_sqlite(cursor):
            return
        values = _default_skill_source_values()
        if values is None:
            return
        now = utc_now_iso()
        # OR IGNORE on the partial-unique default index: two workers racing the
        # fail-open migration lock must not produce two default sources.
        cursor.execute(
            "INSERT OR IGNORE INTO skill_sources "
            "(id, name, url, ref, ref_type, is_default, enabled, priority, "
            " last_sync_status, created_by, follows_bundled_pin, "
            " created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                values["id"], values["name"], values["url"], values["ref"],
                values["ref_type"], values["is_default"], values["enabled"],
                values["priority"], values["last_sync_status"],
                values["created_by"], values["follows_bundled_pin"], now, now,
            ),
        )
        conn.commit()
        print(_DEFAULT_SOURCE_SEED_NOTE % (values["url"], values["ref"]))
    except Exception as e:
        print(f"WARNING: [ent#237] default skills source seed skipped ({e}); "
              f"the library starts empty until an admin adds a source")


def _seed_fresh_install_skill_source_engine():
    """Default-source seed — engine-based path for PostgreSQL (#300).

    Mirrors `_seed_fresh_install_skill_source`; see it for the rationale.
    """
    from sqlalchemy import func, select

    from db.engine import get_engine, make_insert
    from db.tables import skill_sources, users

    try:
        values = _default_skill_source_values()
        if values is None:
            return
        with get_engine().begin() as conn:
            if conn.execute(select(func.count()).select_from(users)).scalar():
                return
            now = utc_now_iso()
            conn.execute(
                make_insert(skill_sources)
                .values(created_at=now, updated_at=now, **values)
                .on_conflict_do_nothing()
            )
        print(_DEFAULT_SOURCE_SEED_NOTE % (values["url"], values["ref"]))
    except Exception as e:
        print(f"WARNING: [ent#237] default skills source seed skipped ({e}); "
              f"the library starts empty until an admin adds a source")


def _seed_fresh_install_retention_engine():
    """Fresh-install retention seed — engine-based path for PostgreSQL (#300).

    Mirrors `_seed_fresh_install_retention`; see it for the rationale. Same
    fail-safe contract: never raises, and a skip leaves the wide code defaults
    in place.
    """
    from sqlalchemy import func, select

    from config import COMMUNITY_FRESH_INSTALL_SEED
    from db.engine import get_engine, make_insert
    from db.tables import system_settings, users

    try:
        with get_engine().begin() as conn:
            count = conn.execute(select(func.count()).select_from(users)).scalar()
            if count:
                return
            now = utc_now_iso()
            for key, value in COMMUNITY_FRESH_INSTALL_SEED.items():
                conn.execute(
                    make_insert(system_settings)
                    .values(key=key, value=value, updated_at=now)
                    .on_conflict_do_nothing(index_elements=["key"])
                )
        print(_FRESH_INSTALL_SEED_NOTE % ", ".join(
            f"{k}={v}d" for k, v in sorted(COMMUNITY_FRESH_INSTALL_SEED.items())
        ))
    except Exception as e:
        print(f"WARNING: [#1638] retention seed skipped ({e}); "
              f"install keeps the default (wider) retention windows")


def _seed_retention_windows_engine():
    """Retention-window seed — engine-based path for PostgreSQL (#2085).

    Mirrors `_seed_retention_windows`; see it for the rationale, the ordering
    requirement, and the fail-safe contract. Same must-run-AFTER relationship
    with `_seed_fresh_install_retention_engine`.
    """
    from sqlalchemy import select

    from db.engine import get_engine, make_insert
    from db.tables import system_settings

    try:
        pairs = _retention_window_seed_values()
        now = utc_now_iso()
        with get_engine().begin() as conn:
            existing = {
                row[0]
                for row in conn.execute(
                    select(system_settings.c.key).where(
                        system_settings.c.key.in_([k for k, _ in pairs])
                    )
                )
            }
            seeded = []
            for key, value in pairs:
                if key in existing:
                    continue
                conn.execute(
                    make_insert(system_settings)
                    .values(key=key, value=value, updated_at=now)
                    .on_conflict_do_nothing(index_elements=["key"])
                )
                seeded.append(f"{key}={value}")
        if seeded:
            print(_RETENTION_WINDOW_SEED_NOTE % (len(seeded), ", ".join(sorted(seeded))))
    except Exception as e:
        print(f"WARNING: [#2085] retention window seed skipped ({e}); "
              f"install keeps resolving unset windows from the code defaults")



_SETUP_COMPLETED_RECONCILE_NOTE = (
    "[#2381] Admin account is provisioned — setting setup_completed=true. The "
    "unauthenticated first-run wizard is now closed and login is permitted."
)

_SETUP_COMPLETED_RECONCILE_SKIPPED = (
    "WARNING: [#2381] setup_completed reconciliation skipped (%s). The install "
    "keeps today's behaviour and converges on the next boot."
)


def _mark_setup_completed_if_provisioned(cursor, conn):
    """Set `setup_completed` when a usable admin account exists (#2381).

    Deliberately NOT a migration. The existing `setup_completed_backfill`
    migration asks this same question during `run_all_migrations`, which on a
    fresh install runs while `users` is still empty — so it finds nothing, does
    nothing, and is then recorded in `schema_migrations` as applied. It can
    never answer correctly for anyone. A *new* migration would inherit the same
    once-only semantics; a boot-time reconciliation re-runs every start, so an
    install already stuck in the exposed state converges on its next restart
    instead of staying exposed forever.

    Covers both of `_ensure_admin_user`'s branches by asking about the RESULT
    rather than the action: create, env-password re-sync, and already-correct
    all end in the same observable state, and all three mean the same thing —
    somebody can log in, so the wizard has nothing left to do.

    The other branch — no admin, flag left alone — is not only a dev leftover.
    Since trinity-enterprise#580 it is how a marketplace one-click image boots on
    purpose (`ADMIN_PASSWORD` blank, `ADMIN_PASSWORD_SOURCE=browser`): the first
    visitor creates the admin at /setup. Its residual risk is accepted and
    written down in `docs/DEPLOYMENT.md` → Security Recommendations.

    Fails SAFE and never raises. `init_database` runs at import time, so raising
    here would crash-loop the backend permanently (the `_seed_fresh_install_*`
    contract). A skipped write costs one more boot in the old behaviour; a raise
    costs an instance that will not start at all.
    """
    try:
        cursor.execute(
            "SELECT password_hash FROM users WHERE username = ?",
            (admin_username(),),
        )
        row = cursor.fetchone()
        email, allow_listed = None, False
        if row is not None and not is_usable_password_hash(row[0]):
            # #1930: a password-less admin is set up once its email is on the
            # sign-in allow-list. Read only here, so the password path asks
            # exactly what it asked before.
            cursor.execute("SELECT email FROM users WHERE username = ?", (admin_username(),))
            email = (cursor.fetchone() or (None,))[0]
            if email:
                cursor.execute(
                    "SELECT 1 FROM email_whitelist WHERE lower(email) = lower(?)",
                    (email,),
                )
                allow_listed = cursor.fetchone() is not None
        if row is None or not admin_counts_as_set_up(row[0], email, allow_listed):
            # No usable admin: this install genuinely needs the wizard, and it
            # is the only way in (login is gated on the same flag). Leave it.
            return

        cursor.execute(
            "SELECT value FROM system_settings WHERE key = 'setup_completed'"
        )
        current = cursor.fetchone()
        if current is not None and current[0] == "true":
            return

        cursor.execute(
            "INSERT OR REPLACE INTO system_settings (key, value, updated_at) "
            "VALUES ('setup_completed', 'true', ?)",
            (utc_now_iso(),),
        )
        conn.commit()
        print(_SETUP_COMPLETED_RECONCILE_NOTE)
    except Exception as e:
        print(_SETUP_COMPLETED_RECONCILE_SKIPPED % e)


def _mark_setup_completed_if_provisioned_engine():
    """Engine-based twin of `_mark_setup_completed_if_provisioned` (#2381).

    PostgreSQL previously had no writer for this key whatsoever — the SQLite
    bespoke runner owns `setup_completed_backfill` and no Alembic revision
    touches the key — so every PG install ran permanently with the flag absent
    and the unauthenticated first-run endpoint open.

    Same fail-safe contract as the SQLite twin: never raises.
    """
    try:
        existing = UserOperations().get_user_by_username(admin_username())
        if existing is None:
            return
        email = existing.get("email")
        # #1930: a password-less admin counts once its email is allow-listed.
        allow_listed = (
            not is_usable_password_hash(existing.get("password"))
            and bool(email)
            and EmailAuthOperations(None).is_email_whitelisted(email)
        )
        if not admin_counts_as_set_up(existing.get("password"), email, allow_listed):
            return

        settings_ops = SettingsOperations()
        if settings_ops.get_setting_value("setup_completed", "false") == "true":
            return

        settings_ops.set_setting("setup_completed", "true")
        print(_SETUP_COMPLETED_RECONCILE_NOTE)
    except Exception as e:
        print(_SETUP_COMPLETED_RECONCILE_SKIPPED % e)


def _record_install_source(cursor, conn):
    """Record HOW this instance was installed, once, at first boot (#2380).

    Reads `TRINITY_INSTALL_SOURCE` (written into `.env` by whatever provisioned
    the box — a Marketplace Packer script, cloud-init, `start.sh`) and persists
    it to `system_settings`. Every later read goes to the row, not the env, so
    provenance survives an operator editing `.env`, a compose change, or a
    migration to a different host.

    **Write-once, first-writer-wins.** An already-recorded value is never
    overwritten, only logged if it disagrees. Provenance is a historical fact
    about an installation event, not a setting: if a later `.env` edit could
    rewrite it, then it would answer "what does this box currently claim" rather
    than "how was this box installed", and the marketplace gate would become
    self-assertable by anyone who can edit a file.

    **An unrecognised value records NOTHING** — not the value, and not
    `unknown`. Recording `unknown` would combine with write-once to freeze a
    typo permanently; leaving the row absent reads as `unknown` all the same
    (see `settings_service.get_install_source`) while letting a corrected marker
    land on the next boot.

    Deliberately NOT a migration, for #2381's reason: a migration runs once and
    records itself, so an instance provisioned before it — or one whose marker
    was fixed afterwards — could never be answered. A boot-time recorder
    converges on the next restart.

    No ordering requirement against the seeds or `_ensure_admin_user`; it needs
    only `system_settings` to exist. Do not add one.

    Fails SAFE and never raises. `init_database` runs at import time, so a raise
    here would crash-loop the backend permanently (the `_seed_fresh_install_*`
    contract). The cost of a skip is a hidden guide; the cost of a raise is an
    instance that does not start.
    """
    try:
        # Imported inside the guard, like everything else here: an import that
        # raised outside it would defeat the fail-safe contract this docstring
        # promises, on a function that runs at import time.
        from config import (
            INSTALL_SOURCE_SETTING_KEY,
            INSTALL_SOURCE_VALUES,
            TRINITY_INSTALL_SOURCE,
        )

        declared = TRINITY_INSTALL_SOURCE
        if not declared:
            return
        if declared not in INSTALL_SOURCE_VALUES:
            print(_INSTALL_SOURCE_INVALID_NOTE % (
                declared, ", ".join(sorted(INSTALL_SOURCE_VALUES))
            ))
            return

        cursor.execute(
            "SELECT value FROM system_settings WHERE key = ?",
            (INSTALL_SOURCE_SETTING_KEY,),
        )
        row = cursor.fetchone()
        existing = (row[0] or "").strip() if row is not None else ""
        if existing:
            if existing.lower() != declared:
                print(_INSTALL_SOURCE_CONFLICT_NOTE % (declared, existing))
            return

        # INSERT OR IGNORE, matching the seeds beside this one — write-once is
        # then enforced by the PRIMARY KEY rather than resting solely on the
        # SELECT above, which is a separate statement and therefore a
        # check-then-act. OR REPLACE would overwrite on any path that reached
        # here with a row already present.
        #
        # A row holding an EMPTY value is the one case the two disagree about:
        # the read above treats it as absent (it carries no provenance), so the
        # INSERT is attempted and correctly ignored, leaving the empty row. That
        # is deliberate — an empty row can only come from a direct DB write, and
        # silently upgrading someone's manual edit into a recorded provenance
        # value is exactly the self-assertion this design refuses.
        cursor.execute(
            "INSERT OR IGNORE INTO system_settings (key, value, updated_at) "
            "VALUES (?, ?, ?)",
            (INSTALL_SOURCE_SETTING_KEY, declared, utc_now_iso()),
        )
        conn.commit()
        if cursor.rowcount:
            print(_INSTALL_SOURCE_RECORDED_NOTE % declared)
    except Exception as e:
        print(_INSTALL_SOURCE_SKIPPED_NOTE % e)


def _record_install_source_engine():
    """Engine-based twin of `_record_install_source` (#2380).

    Same write-once contract and the same fail-safe guarantee; see that
    docstring for why each property is load-bearing.
    """
    try:
        from config import (
            INSTALL_SOURCE_SETTING_KEY,
            INSTALL_SOURCE_VALUES,
            TRINITY_INSTALL_SOURCE,
        )

        declared = TRINITY_INSTALL_SOURCE
        if not declared:
            return
        if declared not in INSTALL_SOURCE_VALUES:
            print(_INSTALL_SOURCE_INVALID_NOTE % (
                declared, ", ".join(sorted(INSTALL_SOURCE_VALUES))
            ))
            return

        settings_ops = SettingsOperations()
        # `.strip()` so an empty-or-whitespace row reads as absent on BOTH
        # backends — the SQLite twin's `row[0]` and this accessor's `""` default
        # must not disagree about what counts as "already recorded". This read
        # exists only to LOG a disagreement; the write below is what enforces
        # write-once, so nothing rests on the gap between the two.
        existing = (settings_ops.get_setting_value(INSTALL_SOURCE_SETTING_KEY, "") or "").strip()
        if existing:
            if existing.lower() != declared:
                print(_INSTALL_SOURCE_CONFLICT_NOTE % (declared, existing))
            return

        # `insert_setting_if_absent`, never `set_setting` — the latter is an
        # upsert and now refuses this key outright. Write-once is enforced by
        # the PRIMARY KEY here exactly as `INSERT OR IGNORE` does on the SQLite
        # arm, so neither backend rests it on the SELECT above.
        if settings_ops.insert_setting_if_absent(INSTALL_SOURCE_SETTING_KEY, declared):
            print(_INSTALL_SOURCE_RECORDED_NOTE % declared)
    except Exception as e:
        print(_INSTALL_SOURCE_SKIPPED_NOTE % e)


# Blank ADMIN_PASSWORD is a supported boot (ent#580: a marketplace image claimed
# in the browser), so this says what happens next rather than "set the variable".
_NO_ADMIN_AT_BOOT_NOTE = (
    "ADMIN_PASSWORD not set - no admin account created at boot. The first "
    "visitor to the web UI creates it at /setup (set ADMIN_PASSWORD to "
    "provision it here instead)."
)


# #3825: printed when boot leaves the admin password alone because it was
# changed in the app after this ADMIN_PASSWORD value was applied. Literal text
# plus the username only: nothing derived from either password reaches a log.
_ADMIN_ENV_SKIPPED_NOTE = (
    "ADMIN_PASSWORD not re-applied to admin user '%s': the password was changed "
    "in the app after this value was applied. To reset it from .env, set a "
    "different value and restart."
)


def _ensure_admin_user_engine():
    """Ensure the admin user exists — engine-based path for PostgreSQL (#300).

    Reuses the dialect-agnostic ``UserOperations`` (already on SQLAlchemy Core)
    instead of the raw-cursor sqlite path. Creates the admin on a fresh DB, and
    re-applies the env password only when it differs from the one last applied
    (#3825, ``utils.admin_identity.env_apply_decision``).
    """
    from db.settings import SettingsOperations
    from utils.admin_identity import (
        ADMIN_ENV_FINGERPRINT_KEY, ENV_APPLY, ENV_SKIP, env_apply_decision, fingerprint_value,
    )

    admin_password = os.getenv("ADMIN_PASSWORD", "")
    name = admin_username()
    if not admin_password:
        print(_NO_ADMIN_AT_BOOT_NOTE)
        return

    from passlib.context import CryptContext
    pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

    user_ops = UserOperations()
    settings_ops = SettingsOperations()
    existing = user_ops.get_user_by_username(name)
    if existing is None:
        user_ops.update_user_password(name, pwd_context.hash(admin_password))
        settings_ops.set_setting(
            ADMIN_ENV_FINGERPRINT_KEY, fingerprint_value(name, pwd_context.hash(admin_password)))
        print(f"Created admin user '{name}' with hashed password")
        return

    action, record = env_apply_decision(
        admin_password, existing.get("password"),
        settings_ops.get_setting_value(ADMIN_ENV_FINGERPRINT_KEY), name, pwd_context.verify,
    )
    if action == ENV_APPLY:
        user_ops.update_user_password(name, pwd_context.hash(admin_password))
        print(f"Updated admin user '{name}' password")
    elif action == ENV_SKIP:
        print(_ADMIN_ENV_SKIPPED_NOTE % name)
    if record:
        settings_ops.set_setting(
            ADMIN_ENV_FINGERPRINT_KEY, fingerprint_value(name, pwd_context.hash(admin_password)))


def _record_admin_env_fingerprint(cursor, conn, name, hashed):
    """SQLite half of the #3825 fingerprint write (see `env_apply_decision`)."""
    from utils.admin_identity import ADMIN_ENV_FINGERPRINT_KEY, fingerprint_value

    cursor.execute(
        "INSERT INTO system_settings (key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (ADMIN_ENV_FINGERPRINT_KEY, fingerprint_value(name, hashed), utc_now_iso()),
    )
    conn.commit()


def _ensure_admin_user(cursor, conn):
    """Ensure the admin user exists with properly hashed password.

    Re-applies `ADMIN_PASSWORD` only when it differs from the value last applied
    (#3825), so a password changed in the app survives a restart."""
    from utils.admin_identity import (
        ADMIN_ENV_FINGERPRINT_KEY, ENV_APPLY, ENV_SKIP, env_apply_decision,
    )

    admin_password = os.getenv("ADMIN_PASSWORD", "")
    name = admin_username()

    # Warn operators if ADMIN_PASSWORD doesn't meet complexity requirements
    if admin_password:
        try:
            from utils.password_validation import validate_password_strength
            pw_errors = validate_password_strength(admin_password)
            if pw_errors:
                # The rules, never which ones failed: the failures give away the
                # password's length, its missing character classes and whether
                # it is on the public common-password list (trinity-enterprise#1117).
                print("WARNING: ADMIN_PASSWORD does not meet complexity requirements:")
                print("         Rules: 12-128 characters; at least one uppercase, lowercase, digit and special character; not a common password")
        except ImportError:
            pass  # password_validation module not available during early init

    cursor.execute("SELECT id, password_hash FROM users WHERE username = ?", (name,))
    existing = cursor.fetchone()

    if existing is None:
        # Create admin user
        if not admin_password:
            print(_NO_ADMIN_AT_BOOT_NOTE)
            return

        now = utc_now_iso()
        # Hash password using bcrypt
        from passlib.context import CryptContext
        pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
        hashed = pwd_context.hash(admin_password)

        cursor.execute("""
            INSERT INTO users (username, password_hash, role, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
        """, (name, hashed, "admin", now, now))
        conn.commit()
        _record_admin_env_fingerprint(cursor, conn, name, pwd_context.hash(admin_password))
        print(f"Created admin user '{name}' with hashed password")
        return

    if not admin_password:
        return

    from passlib.context import CryptContext
    pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

    cursor.execute("SELECT value FROM system_settings WHERE key = ?", (ADMIN_ENV_FINGERPRINT_KEY,))
    row = cursor.fetchone()
    action, record = env_apply_decision(
        admin_password, existing[1], row[0] if row else None, name, pwd_context.verify,
    )
    if action == ENV_APPLY:
        if existing[1] and not existing[1].startswith("$2"):
            print(f"Migrating admin user '{name}' password from plaintext to bcrypt")
        else:
            print(f"Environment password changed - updating admin user '{name}'")
        cursor.execute("""
            UPDATE users SET password_hash = ?, updated_at = ?
            WHERE username = ?
        """, (pwd_context.hash(admin_password), utc_now_iso(), name))
        conn.commit()
    elif action == ENV_SKIP:
        print(_ADMIN_ENV_SKIPPED_NOTE % name)
    if record:
        _record_admin_env_fingerprint(cursor, conn, name, pwd_context.hash(admin_password))


class DatabaseManager:
    """
    Manages SQLite database operations for Trinity platform.

    This class composes operations from specialized submodules:
    - User management: db/users.py
    - Agent ownership/sharing: db/agents.py
    - MCP API keys: db/mcp_keys.py
    - Schedules/executions: db/schedules.py
    - Chat sessions/messages: db/chat.py
    - Activity stream: db/activities.py

    All methods are delegated to the appropriate submodule while
    maintaining the same interface for backward compatibility.
    """

    def __init__(self):
        init_database()

        # Initialize operation handlers
        self._user_ops = UserOperations()
        self._agent_ops = AgentOperations(self._user_ops)
        self._mcp_key_ops = McpKeyOperations(self._user_ops)
        self._schedule_ops = ScheduleOperations(self._user_ops, self._agent_ops)
        self._chat_ops = ChatOperations()
        self._session_ops = SessionOperations()
        self._activity_ops = ActivityOperations()
        self._report_ops = ReportOperations()
        self._canvas_ops = CanvasOperations()
        self._canvas_share_ops = CanvasShareOperations()
        self._skill_gate_request_ops = SkillGateRequestOperations()
        self._user_preference_ops = UserPreferenceOperations()
        self._product_event_ops = ProductEventOperations()
        self._evaluation_ops = EvaluationOperations()
        self._reminder_ops = RemindersOperations()
        self._connector_ops = ConnectorOperations()
        self._permission_ops = PermissionOperations(self._user_ops, self._agent_ops)
        self._shared_folder_ops = SharedFolderOperations(self._permission_ops)
        self._agent_shared_files_ops = AgentSharedFilesOperations()
        self._settings_ops = SettingsOperations()
        self._public_link_ops = PublicLinkOperations(self._user_ops, self._agent_ops)
        self._memory_fact_ops = MemoryFactOperations()  # trinity-enterprise#1022
        self._email_auth_ops = EmailAuthOperations(self._user_ops)
        self._skills_ops = SkillsOperations()
        self._skill_sets_ops = SkillSetsOperations()
        self._role_readiness_ops = RoleReadinessOperations()
        self._capability_grant_ops = CapabilityGrantOperations()
        self._peer_skill_grant_ops = PeerSkillGrantOperations()  # ent#662
        self._skill_gate_ops = SkillGateOperations()
        self._seat_decision_ops = SeatDecisionOperations()
        self._seat_ask_class_ops = SeatAskClassStateOperations()
        self._skill_sources_ops = SkillSourcesOperations()
        self._public_chat_ops = PublicChatOperations()
        self._tag_ops = TagOperations()
        self._system_view_ops = SystemViewOperations()
        self._notification_ops = NotificationOperations()
        self._subscription_ops = SubscriptionOperations()
        self._monitoring_ops = MonitoringOperations()
        self._dashboard_history_ops = DashboardHistoryOperations()
        self._slack_ops = SlackOperations()
        self._slack_channel_ops = SlackChannelOperations()
        self._nevermined_ops = NeverminedOperations()
        self._nevermined_delegation_ops = NeverminedDelegationOperations()  # ent#966
        self._operator_queue_ops = OperatorQueueOperations()
        self._queue_mention_ops = QueueMentionOperations()  # trinity-enterprise#631
        self._event_subscription_ops = EventSubscriptionOperations()
        self._telegram_channel_ops = TelegramChannelOperations()
        self._whatsapp_channel_ops = WhatsAppChannelOperations()
        self._voip_ops = VoipOperations()
        self._access_request_ops = AccessRequestOperations()
        self._channel_client_block_ops = ChannelClientBlockOperations()
        self._audit_ops = PlatformAuditOperations()
        self._canary_ops = CanaryOperations()
        self._compatibility_ops = CompatibilityOperations()  # #668 agent compatibility
        self._metric_definition_ops = MetricDefinitionOperations()  # ent#477 metric registry
        self._metric_point_ops = MetricPointOperations()  # ent#478 recorded points
        self._guardrail_event_ops = GuardrailEventOperations()  # ent#165 guardrail events
        self._sync_state_ops = SyncStateOperations()  # #389 sync health
        self._idempotency_ops = IdempotencyOperations()  # RELIABILITY-006, #525
        self._loop_ops = LoopOperations()  # #740 sequential agent loops
        self._terms_ops = TermsOperations()  # trinity-enterprise#1107 terms acceptances

    # =========================================================================
    # User Management (delegated to db/users.py)
    # =========================================================================

    def get_user_by_username(self, username: str):
        return self._user_ops.get_user_by_username(username)

    def get_user_by_auth0_sub(self, auth0_sub: str):
        return self._user_ops.get_user_by_auth0_sub(auth0_sub)

    def get_user_by_id(self, user_id: int):
        return self._user_ops.get_user_by_id(user_id)

    def get_users_by_ids(self, user_ids):
        return self._user_ops.get_users_by_ids(user_ids)

    def get_user_by_email(self, email: str):
        return self._user_ops.get_user_by_email(email)

    def get_users_by_emails(self, emails):
        # #4671: the batch form — one query, and it answers the per-email read
        # for the rest of a `request_memo.scope()`.
        return self._user_ops.get_users_by_emails(emails)

    def create_user(self, user_data: UserCreate):
        return self._user_ops.create_user(user_data)

    def update_user(self, username: str, updates: dict):
        return self._user_ops.update_user(username, updates)

    def update_last_login(self, username: str):
        return self._user_ops.update_last_login(username)

    def update_user_password(self, username: str, hashed_password: str, email: str = None):
        return self._user_ops.update_user_password(username, hashed_password, email=email)

    def get_or_create_auth0_user(self, auth0_sub: str, email: str, name: str = None, picture: str = None):
        return self._user_ops.get_or_create_auth0_user(auth0_sub, email, name, picture)

    def list_users(self):
        return self._user_ops.list_users()

    # trinity-enterprise#1153 — the one people search; only people_search_service calls it
    def people_scope_agent_reach(self, agent_names):
        return self._user_ops.people_scope_agent_reach(agent_names)

    def people_scope_share_candidates(self, agent_name):
        return self._user_ops.people_scope_share_candidates(agent_name)

    def search_people(self, scope, query, *, exclude_email=None, limit=8):
        return self._user_ops.search_people(scope, query, exclude_email=exclude_email, limit=limit)

    # trinity-enterprise#631 — the send-time check: may this address be tagged here
    def get_taggable_person(self, agent_names, email):
        return self._user_ops.get_taggable_person(agent_names, email)

    def update_user_role(self, username: str, role: str):
        return self._user_ops.update_user_role(username, role)

    # abilityai/trinity-enterprise#863 — the live-connection re-check's batched reads
    def get_users_access_state(self, usernames):
        return self._user_ops.get_users_access_state(usernames)

    def get_keys_active(self, key_ids):
        return self._mcp_key_ops.get_keys_active(key_ids)

    # --- Per-user GitHub PAT (ent#162) ---

    def get_user_github_pat(self, user_id: int):
        return self._user_ops.get_user_github_pat(user_id)

    def set_user_github_pat(self, user_id: int, pat: str) -> bool:
        return self._user_ops.set_user_github_pat(user_id, pat)

    def clear_user_github_pat(self, user_id: int) -> bool:
        return self._user_ops.clear_user_github_pat(user_id)

    def has_user_github_pat(self, user_id: int) -> bool:
        return self._user_ops.has_user_github_pat(user_id)

    # =========================================================================
    # Agent Ownership Management (delegated to db/agents.py)
    # =========================================================================

    def register_agent_owner(self, agent_name: str, owner_username: str, is_system: bool = False, require_email: bool = False, **kwargs):
        # **kwargs carries the trinity-enterprise#69 ephemeral/provenance
        # fields (is_ephemeral, ephemeral_max_executions, ephemeral_expires_at,
        # spawned_by_agent, spawned_by_key_id, max_parallel_tasks).
        return self._agent_ops.register_agent_owner(agent_name, owner_username, is_system, require_email, **kwargs)

    # --- Ephemeral "ghost" agents (trinity-enterprise#69) ---

    def get_agent_ephemeral_info(self, agent_name: str):
        return self._agent_ops.get_agent_ephemeral_info(agent_name)

    def mark_ephemeral_discard_intent(self, agent_name: str):
        return self._agent_ops.mark_ephemeral_discard_intent(agent_name)

    def count_ephemeral_budget_usage(self, agent_name: str, exclude_execution_id=None):
        return self._agent_ops.count_ephemeral_budget_usage(
            agent_name, exclude_execution_id=exclude_execution_id
        )

    def find_discardable_ephemeral_agents(self, limit: int = 50):
        return self._agent_ops.find_discardable_ephemeral_agents(limit)

    def count_live_ephemeral_agents_for_owner(self, owner_id: int):
        return self._agent_ops.count_live_ephemeral_agents_for_owner(owner_id)

    def purge_ephemeral_agent_ownership(self, agent_name: str):
        return self._agent_ops.purge_ephemeral_agent_ownership(agent_name)

    def get_agent_owner(self, agent_name: str):
        return self._agent_ops.get_agent_owner(agent_name)

    def get_agent_owners(self, agent_names):
        # #4671: the batch form of `get_agent_owner`.
        return self._agent_ops.get_agent_owners(agent_names)

    def get_agents_by_owner(self, owner_username: str):
        return self._agent_ops.get_agents_by_owner(owner_username)

    def count_non_system_agents(self) -> int:
        return self._agent_ops.count_non_system_agents()

    def delete_agent_ownership(self, agent_name: str, *, expected_id=None):
        return self._agent_ops.delete_agent_ownership(agent_name, expected_id=expected_id)

    def get_agent_row_id(self, agent_name: str):
        return self._agent_ops.get_agent_row_id(agent_name)

    def deactivate_agent_mcp_keys(self, agent_name: str) -> int:
        """Deactivate an agent's agent/connector-scoped MCP keys (#1811)."""
        return self._agent_ops.deactivate_agent_mcp_keys(agent_name)

    def reconcile_spawn_key_id(self, agent_name: str, current_key_id: str) -> int:
        """#1854: re-point a parent's spawned children at its current key id."""
        return self._agent_ops.reconcile_spawn_key_id(agent_name, current_key_id)

    def list_agents_spawned_by_key(self, agent_name: str, key_id: str) -> List[str]:
        """ent#629: live agents spawned by `agent_name` with key `key_id`."""
        return self._agent_ops.list_agents_spawned_by_key(agent_name, key_id)

    def list_agent_created_agent_names(self) -> List[str]:
        """ent#591: live agents another agent created (the bound's impact read)."""
        return self._agent_ops.list_agent_created_agent_names()

    def purge_agent_ownership(self, agent_name: str, *, expected_id=None):
        return self._agent_ops.purge_agent_ownership(agent_name, expected_id=expected_id)

    def find_soft_deleted_agents_past_retention(self, retention_days: int, limit: int = 5000):
        return self._agent_ops.find_soft_deleted_agents_past_retention(retention_days, limit)

    def is_agent_name_reserved(self, agent_name: str):
        return self._agent_ops.is_agent_name_reserved(agent_name)

    def is_agent_live(self, agent_name: str):
        return self._agent_ops.is_agent_live(agent_name)

    # #1664: Docker data-volume identity. `is_volume_base_reserved` is the
    # volume-ownership predicate the #1581 orphan sweep must use instead of
    # `is_agent_name_reserved` — a renamed agent's volumes keep the pre-rename
    # base, so asking "is this a live agent NAME?" marks live data an orphan.
    # ent#181: the human-facing label. `display_label` is presentation only —
    # `agent_name` (the slug) remains the identity everything else keys on.
    def get_display_label(self, agent_name: str):
        return self._agent_ops.get_display_label(agent_name)

    def get_display_name(self, agent_name: str):
        return self._agent_ops.get_display_name(agent_name)

    def get_display_labels_for_agents(self, agent_names):
        return self._agent_ops.get_display_labels_for_agents(agent_names)

    def set_display_label(self, agent_name: str, label):
        return self._agent_ops.set_display_label(agent_name, label)

    # trinity-enterprise#1385: the owner's own OpenCode provider ({id, base_url}).
    def get_agent_opencode_provider(self, agent_name: str):
        return self._agent_ops.get_agent_opencode_provider(agent_name)

    def set_agent_opencode_provider(self, agent_name: str, provider):
        return self._agent_ops.set_agent_opencode_provider(agent_name, provider)

    def is_volume_base_reserved(self, volume_base: str, exclude_agent=None):
        # #1671: `exclude_agent` = "does anyone ELSE claim this base?" — the
        # rename gate passes the renaming agent so a rename-back isn't refused.
        return self._agent_ops.is_volume_base_reserved(
            volume_base, exclude_agent=exclude_agent
        )

    def get_volume_base_name(self, agent_name: str):
        return self._agent_ops.get_volume_base_name(agent_name)

    def get_volume_base_pin(self, agent_name: str):
        return self._agent_ops.get_volume_base_pin(agent_name)

    # #4889: who holds a name, and moving a deleted agent off it.
    def get_name_holder(self, agent_name: str):
        return self._agent_ops.get_name_holder(agent_name)

    def get_volume_base_holder(self, volume_base: str):
        return self._agent_ops.get_volume_base_holder(volume_base)

    def move_deleted_agent_to(self, agent_name: str, archive_name: str):
        return self._agent_ops.move_deleted_agent_to(agent_name, archive_name)

    def set_volume_base_name(self, agent_name: str, volume_base: str):
        return self._agent_ops.set_volume_base_name(agent_name, volume_base)

    def recover_agent_ownership(self, agent_name: str):
        return self._agent_ops.recover_agent_ownership(agent_name)

    def list_soft_deleted_agents(self, limit: int = 200):
        return self._agent_ops.list_soft_deleted_agents(limit)

    def rename_agent(self, old_name: str, new_name: str):
        return self._agent_ops.rename_agent(old_name, new_name)


    def can_user_access_agent(self, username: str, agent_name: str):
        return self._agent_ops.can_user_access_agent(username, agent_name)

    def can_user_delete_agent(self, username: str, agent_name: str):
        return self._agent_ops.can_user_delete_agent(username, agent_name)

    def can_user_rename_agent(self, username: str, agent_name: str):
        return self._agent_ops.can_user_rename_agent(username, agent_name)

    def is_system_agent(self, agent_name: str):
        return self._agent_ops.is_system_agent(agent_name)

    # Access policy (issue #311)
    def get_access_policy(self, agent_name: str):
        return self._agent_ops.get_access_policy(agent_name)

    def set_access_policy(
        self, agent_name: str, require_email: bool, open_access: bool, group_auth_mode: str = "none"
    ):
        return self._agent_ops.set_access_policy(agent_name, require_email, open_access, group_auth_mode)

    def email_has_agent_access(self, agent_name: str, email: str):
        return self._agent_ops.email_has_agent_access(agent_name, email)

    # =========================================================================
    # Agent Sharing Management (delegated to db/agents.py)
    # =========================================================================

    def share_agent(self, agent_name: str, owner_username: str, share_with_email: str):
        return self._agent_ops.share_agent(agent_name, owner_username, share_with_email)

    def unshare_agent(self, agent_name: str, owner_username: str, share_with_email: str):
        return self._agent_ops.unshare_agent(agent_name, owner_username, share_with_email)

    def unshare_agent_withdrawing_edges(self, agent_name: str, owner_username: str, share_with_email: str):
        return self._agent_ops.unshare_agent_withdrawing_edges(agent_name, owner_username, share_with_email)

    def get_agent_shares(self, agent_name: str):
        return self._agent_ops.get_agent_shares(agent_name)

    def get_agent_operator_access(self, agent_name: str):
        return self._agent_ops.get_agent_operator_access(agent_name)

    def get_shared_agents(self, username: str):
        return self._agent_ops.get_shared_agents(username)

    def get_agents_shared_with_email(self, email: str):
        return self._agent_ops.get_agents_shared_with_email(email)

    def is_agent_shared_with_user(self, agent_name: str, username: str):
        return self._agent_ops.is_agent_shared_with_user(agent_name, username)

    def agents_shared_with_user(self, agent_names, username: str):
        # #4671: the batch form of `is_agent_shared_with_user`.
        return self._agent_ops.agents_shared_with_user(agent_names, username)

    def share_pairs(self, agent_names, emails):
        # trinity-enterprise#1623: the shares among agents × emails, one query.
        return self._agent_ops.share_pairs(agent_names, emails)

    def can_user_share_agent(self, username: str, agent_name: str):
        return self._agent_ops.can_user_share_agent(username, agent_name)

    def delete_agent_shares(self, agent_name: str):
        return self._agent_ops.delete_agent_shares(agent_name)

    # =========================================================================
    # Proactive Messaging (Issue #321) - delegated to db/agents.py
    # =========================================================================

    def can_agent_message_email(self, agent_name: str, email: str):
        """Check if agent can send proactive messages to this email."""
        return self._agent_ops.can_agent_message_email(agent_name, email)

    def set_allow_proactive(self, agent_name: str, email: str, allow: bool, setter_username: str):
        """Update allow_proactive flag for a sharing record."""
        return self._agent_ops.set_allow_proactive(agent_name, email, allow, setter_username)

    def get_proactive_enabled_shares(self, agent_name: str):
        """Get all emails that have opted in to proactive messages from this agent."""
        return self._agent_ops.get_proactive_enabled_shares(agent_name)

    # =========================================================================
    # Agent API Key Settings (delegated to db/agents.py)
    # =========================================================================

    def get_use_platform_api_key(self, agent_name: str):
        return self._agent_ops.get_use_platform_api_key(agent_name)

    def set_use_platform_api_key(self, agent_name: str, use_platform_key: bool):
        return self._agent_ops.set_use_platform_api_key(agent_name, use_platform_key)

    # =========================================================================
    # Agent Autonomy Mode (delegated to db/agents.py)
    # =========================================================================

    def get_autonomy_enabled(self, agent_name: str):
        return self._agent_ops.get_autonomy_enabled(agent_name)

    def set_autonomy_enabled(self, agent_name: str, enabled: bool):
        return self._agent_ops.set_autonomy_enabled(agent_name, enabled)

    def transfer_agent_ownership(self, agent_name: str, *, to_user_id: int, expect: dict,
                                 clear_spawn_provenance: bool, clear_ephemeral: bool,
                                 enable_autonomy: bool, restore_spawn_provenance=None):
        """Re-own an agent and its owner-carrying rows under a CAS (ent#1147);
        every side effect is a named, required option — see the mixin."""
        return self._agent_ops.transfer_agent_ownership(
            agent_name, to_user_id=to_user_id, expect=expect,
            clear_spawn_provenance=clear_spawn_provenance,
            clear_ephemeral=clear_ephemeral, enable_autonomy=enable_autonomy,
            restore_spawn_provenance=restore_spawn_provenance,
        )

    def get_all_agents_autonomy_status(self):
        return self._agent_ops.get_all_agents_autonomy_status()

    # =========================================================================
    # Agent File Sharing (outbound — FILES-001)
    # =========================================================================

    def get_file_sharing_enabled(self, agent_name: str):
        return self._agent_ops.get_file_sharing_enabled(agent_name)

    def set_file_sharing_enabled(self, agent_name: str, enabled: bool):
        return self._agent_ops.set_file_sharing_enabled(agent_name, enabled)

    def get_public_volume_name(self, agent_name: str):
        return self._agent_ops.get_public_volume_name(agent_name)

    def get_public_mount_path(self):
        return self._agent_ops.get_public_mount_path()

    # =========================================================================
    # Agent Shared Files (outbound file URLs — FILES-001 Step 3)
    # =========================================================================

    def create_agent_shared_file(self, **kwargs):
        return self._agent_shared_files_ops.create(**kwargs)

    def get_agent_shared_file(self, file_id: str):
        return self._agent_shared_files_ops.get_by_id(file_id)

    def get_agent_shared_file_by_token(self, download_token: str):
        return self._agent_shared_files_ops.get_by_token(download_token)

    def total_shared_file_bytes_for_agent(self, agent_name: str) -> int:
        return self._agent_shared_files_ops.total_bytes_for_agent(agent_name)

    def list_active_shared_files_for_agent(self, agent_name: str) -> list:
        return self._agent_shared_files_ops.list_active_for_agent(agent_name)

    def list_active_shared_files_for_viewer(self, agent_name: str, viewer_email, *, include_owner_only: bool = False) -> list:
        return self._agent_shared_files_ops.list_active_for_viewer(
            agent_name, viewer_email, include_owner_only=include_owner_only)

    def mark_shared_file_downloaded(self, file_id: str) -> None:
        return self._agent_shared_files_ops.mark_downloaded(file_id)

    def revoke_agent_shared_file(self, file_id: str) -> bool:
        return self._agent_shared_files_ops.revoke(file_id)

    def validate_agent_session(self, agent_name: str, session_token: str):
        return self._public_link_ops.validate_agent_session(agent_name, session_token)

    def delete_shared_files_for_agent(self, agent_name: str) -> list:
        return self._agent_shared_files_ops.delete_for_agent(agent_name)

    def delete_expired_and_revoked_shared_files(self, revoke_grace_hours: int = 24) -> list:
        return self._agent_shared_files_ops.delete_expired_and_revoked(revoke_grace_hours=revoke_grace_hours)

    # =========================================================================
    # Batch Metadata Query (N+1 Fix) - delegated to db/agents.py
    # =========================================================================

    def get_all_agent_metadata(self, user_email: str = None):
        return self._agent_ops.get_all_agent_metadata(user_email)

    def get_accessible_agent_names(self, user_email: str, is_admin: bool = False):
        """Get list of agent names the user can access (owned + shared, or all if admin)."""
        return self._agent_ops.get_accessible_agent_names(user_email, is_admin)

    # =========================================================================
    # Agent Resource Limits (delegated to db/agents.py)
    # =========================================================================

    def get_resource_limits(self, agent_name: str):
        return self._agent_ops.get_resource_limits(agent_name)

    def set_resource_limits(self, agent_name: str, memory: str = None, cpu: str = None):
        return self._agent_ops.set_resource_limits(agent_name, memory, cpu)

    # =========================================================================
    # Agent Read-Only Mode (delegated to db/agents.py)
    # =========================================================================

    def get_read_only_mode(self, agent_name: str):
        return self._agent_ops.get_read_only_mode(agent_name)

    def set_read_only_mode(self, agent_name: str, enabled: bool, config: dict = None):
        return self._agent_ops.set_read_only_mode(agent_name, enabled, config)

    def get_full_capabilities(self, agent_name: str) -> bool:
        return self._agent_ops.get_full_capabilities(agent_name)

    def set_full_capabilities(self, agent_name: str, enabled: bool) -> bool:
        return self._agent_ops.set_full_capabilities(agent_name, enabled)

    # =========================================================================
    # Agent Guardrails (GUARD-001)
    # =========================================================================

    def get_guardrails_config(self, agent_name: str, strict: bool = False) -> dict:
        return self._agent_ops.get_guardrails_config(agent_name, strict=strict)

    def set_guardrails_config(self, agent_name: str, config: dict = None) -> bool:
        return self._agent_ops.set_guardrails_config(agent_name, config)

    # Tool access (GUARD-008, trinity-enterprise#341)
    def get_tool_access_row(self, agent_name: str):
        return self._agent_ops.get_tool_access_row(agent_name)

    def write_tool_access_row(self, agent_name: str, **kwargs) -> bool:
        return self._agent_ops.write_tool_access_row(agent_name, **kwargs)

    # =========================================================================
    # Parallel Capacity (delegated to db/agents.py) - CAPACITY-001
    # =========================================================================

    def get_max_parallel_tasks(self, agent_name: str):
        return self._agent_ops.get_max_parallel_tasks(agent_name)

    def set_max_parallel_tasks(self, agent_name: str, max_tasks: int):
        return self._agent_ops.set_max_parallel_tasks(agent_name, max_tasks)

    def get_all_agents_parallel_capacity(self):
        return self._agent_ops.get_all_agents_parallel_capacity()

    # =========================================================================
    # Dispatch Circuit Breaker opt-in (delegated to db/agents.py) - #526
    # =========================================================================

    def get_circuit_breaker_enabled(self, agent_name: str) -> bool:
        return self._agent_ops.get_circuit_breaker_enabled(agent_name)

    def set_circuit_breaker_enabled(self, agent_name: str, enabled: bool) -> bool:
        return self._agent_ops.set_circuit_breaker_enabled(agent_name, enabled)

    def get_all_circuit_breaker_enabled(self):
        return self._agent_ops.get_all_circuit_breaker_enabled()

    # =========================================================================
    # MCP exposure toggle (#846)
    # =========================================================================

    def get_mcp_exposed(self, agent_name: str) -> bool:
        return self._agent_ops.get_mcp_exposed(agent_name)

    def set_mcp_exposed(self, agent_name: str, enabled: bool) -> bool:
        return self._agent_ops.set_mcp_exposed(agent_name, enabled)

    # --- respond→resume opt-in (ent#329) ---

    def get_operator_resume_enabled(self, agent_name: str) -> bool:
        return self._agent_ops.get_operator_resume_enabled(agent_name)

    def set_operator_resume_enabled(self, agent_name: str, enabled) -> bool:
        return self._agent_ops.set_operator_resume_enabled(agent_name, enabled)

    def get_operator_resume_override(self, agent_name: str):
        # ent#1102: the raw tri-state read `wake_policy` makes (ent#1108 made
        # the column NULL / 0 / 1); `get_operator_resume_enabled` COALESCEs.
        return self._agent_ops.get_operator_resume_override(agent_name)

    # --- wake on ending, tri-state (ent#1102) ---
    # None = no opinion, follow the instance default. Read only through
    # services/wake_policy.py, never directly.

    def get_wake_on_ending(self, agent_name: str):
        return self._agent_ops.get_wake_on_ending(agent_name)

    def set_wake_on_ending(self, agent_name: str, enabled) -> bool:
        return self._agent_ops.set_wake_on_ending(agent_name, enabled)

    def get_mcp_exposed_agents(self):
        return self._agent_ops.get_mcp_exposed_agents()

    # ent#157 — A2A inbound-server exposure toggle (OSS primitive; enterprise setter)
    def get_a2a_exposed(self, agent_name: str) -> bool:
        return self._agent_ops.get_a2a_exposed(agent_name)

    def set_a2a_exposed(self, agent_name: str, enabled: bool) -> bool:
        return self._agent_ops.set_a2a_exposed(agent_name, enabled)

    def get_a2a_exposed_agents(self):
        return self._agent_ops.get_a2a_exposed_agents()

    # =========================================================================
    # Per-agent MCP connector (ent#46; OSS-core since #118)
    # =========================================================================
    def get_connector_config(self, agent_name: str):
        return self._connector_ops.get_config(agent_name)

    def upsert_connector_config(self, agent_name, enabled=None, exposed_playbooks=None, *, clear_playbooks=False):
        return self._connector_ops.upsert_config(
            agent_name, enabled=enabled, exposed_playbooks=exposed_playbooks, clear_playbooks=clear_playbooks
        )

    def delete_connector_config(self, agent_name: str):
        return self._connector_ops.delete_config(agent_name)

    def list_connector_enabled_agents(self):
        return self._connector_ops.list_enabled_agents()

    def mint_connector_key(self, agent_name, user_id):
        return self._connector_ops.mint_key(agent_name, user_id)

    def get_connector_key_prefix(self, agent_name):
        return self._connector_ops.get_key_prefix(agent_name)

    def revoke_connector_key(self, agent_name):
        return self._connector_ops.revoke_key(agent_name)

    def regenerate_connector_key(self, agent_name, user_id):
        return self._connector_ops.regenerate_key(agent_name, user_id)

    def get_tts_config(self, agent_name: str):
        return self._agent_ops.get_tts_config(agent_name)

    def set_tts_config(self, agent_name: str, enabled: bool, voice_id):
        return self._agent_ops.set_tts_config(agent_name, enabled, voice_id)

    def set_tts_channel_flags(self, agent_name: str, channels: dict):
        return self._agent_ops.set_tts_channel_flags(agent_name, channels)

    # =========================================================================
    # Execution Timeout (delegated to db/agents.py) - TIMEOUT-001
    # =========================================================================

    def get_execution_timeout(self, agent_name: str) -> int:
        return self._agent_ops.get_execution_timeout(agent_name)

    def get_execution_timeouts(self, agent_names) -> dict:
        # #4672: the batch form of `get_execution_timeout`.
        return self._agent_ops.get_execution_timeouts(agent_names)

    def get_all_execution_timeouts(self) -> dict:
        return self._agent_ops.get_all_execution_timeouts()

    def set_execution_timeout(self, agent_name: str, timeout_seconds: int) -> bool:
        return self._agent_ops.set_execution_timeout(agent_name, timeout_seconds)

    # =========================================================================
    # Backlog Depth (delegated to db/agent_settings/resources.py) - BACKLOG-001
    # =========================================================================

    def get_max_backlog_depth(self, agent_name: str) -> int:
        return self._agent_ops.get_max_backlog_depth(agent_name)

    def set_max_backlog_depth(self, agent_name: str, depth: int) -> bool:
        return self._agent_ops.set_max_backlog_depth(agent_name, depth)

    # =========================================================================
    # Business validation (delegated to db/schedules/cleanup.py) — VALIDATE-001
    # =========================================================================
    #
    # These two were MISSING from the facade (found while building ent#277).
    # `ScheduleCleanupMixin` defines them and `ScheduleOperations` composes it,
    # but nothing re-exported them here — so every call in
    # `services/validation_service.py` raised AttributeError on the first line
    # of `validate_execution`.
    #
    # The failure was invisible: the internal endpoint answers "accepted"
    # immediately and runs validation in a background task whose `except
    # Exception` turns the crash into one log line. An operator who enabled
    # `validation_enabled` got an accepted request, no verdict, no operator-queue
    # item, and a `business_status` that was never even set to
    # `pending_validation` — the very silent-failure mode validation exists to
    # prevent. Same class as the #1539 facade-delegation bug: a mixin method
    # nothing re-exported, which no test using a mocked `db` can see.
    # Keyword-forwarded so a future signature change can't rebind positionally.

    def update_business_status(
        self,
        execution_id: str,
        business_status: str,
        validation_execution_id: str = None,
    ) -> bool:
        return self._schedule_ops.update_business_status(
            execution_id=execution_id,
            business_status=business_status,
            validation_execution_id=validation_execution_id,
        )

    def create_validation_execution(
        self,
        validates_execution_id: str,
        agent_name: str,
        schedule_id: str,
        message: str,
        timeout_seconds: int = 120,
    ):
        return self._schedule_ops.create_validation_execution(
            validates_execution_id=validates_execution_id,
            agent_name=agent_name,
            schedule_id=schedule_id,
            message=message,
            timeout_seconds=timeout_seconds,
        )

    # =========================================================================
    # Backlog Execution Queries (delegated to db/schedules.py) - BACKLOG-001
    # =========================================================================

    def update_execution_to_queued(self, execution_id: str, backlog_metadata: str, queued_at: str, conversation_key: str = None) -> bool:
        return self._schedule_ops.update_execution_to_queued(execution_id, backlog_metadata, queued_at, conversation_key)

    def claim_next_queued(self, agent_name: str, worker_id: str = None, lease_seconds: int = None, interactive_triggers=None, waiting_conversation_prefix: str = None):
        return self._schedule_ops.claim_next_queued(agent_name, worker_id, lease_seconds, interactive_triggers, waiting_conversation_prefix)

    def release_claim_to_queued(self, execution_id: str) -> bool:
        return self._schedule_ops.release_claim_to_queued(execution_id)

    # SUB-003 walk on a pulled turn (#3487)
    def rotate_claim_token(self, execution_id: str, old_token: str, new_token: str) -> bool:
        return self._schedule_ops.rotate_claim_token(execution_id, old_token, new_token)

    def holds_claim_token(self, execution_id: str, claim_token: str) -> bool:
        return self._schedule_ops.holds_claim_token(execution_id, claim_token)

    def set_backlog_metadata_for_token(self, execution_id: str, claim_token: str, backlog_metadata: str) -> bool:
        return self._schedule_ops.set_backlog_metadata_for_token(execution_id, claim_token, backlog_metadata)

    # Lease reaper (#1081 Phase 3 — #429 / #1402)
    def find_expired_leases(self, now_iso: str = None, limit: int = 500):
        return self._schedule_ops.find_expired_leases(now_iso, limit)

    def requeue_expired_lease(self, execution_id: str, now_iso: str = None) -> bool:
        return self._schedule_ops.requeue_expired_lease(execution_id, now_iso)

    def park_expired_lease(self, execution_id: str, error: str, now_iso: str = None) -> bool:
        return self._schedule_ops.park_expired_lease(execution_id, error, now_iso)

    # Physical-occupancy meter (#1081 Phase 3): read-only leased-row counters
    # consumed by CapacityManager's two meter methods. Metering only.
    def count_active_leased_by_agent(self, agent_names, unexpired_at=None):
        # #4635: `unexpired_at` — the stall monitor counts live leases only.
        return self._schedule_ops.count_active_leased_by_agent(
            agent_names, unexpired_at=unexpired_at
        )

    def execution_awaits_claim(self, execution_id: str) -> bool:
        return self._schedule_ops.execution_awaits_claim(execution_id)

    def count_active_leased(self, agent_name: str) -> int:
        return self._schedule_ops.count_active_leased(agent_name)

    def get_queued_count(self, agent_name: str) -> int:
        return self._schedule_ops.get_queued_count(agent_name)

    # Queue-visibility reads (#4257): the receipt's depth, the stall monitor's
    # one scan, and the conversation-serialisation half of the wait reason.
    # Read-only — they return counts, rows and conversation keys, never writes.
    def count_queued_ahead(
        self, agent_name: str, queued_at: Optional[str], execution_id: str
    ) -> int:
        return self._schedule_ops.count_queued_ahead(agent_name, queued_at, execution_id)

    def oldest_queued_head_per_agent(self, agent_names=None, *, claimable=False):
        return self._schedule_ops.oldest_queued_head_per_agent(
            agent_names, claimable=claimable
        )

    def running_conversation_keys_by_agent(self, agent_names):
        # #4635: the #2843 guard's read, for every agent with a head in one query.
        return self._schedule_ops.running_conversation_keys_by_agent(agent_names)

    def cancel_queued_execution(
        self, execution_id: str, reason: str = "cancelled", status: str = "cancelled"
    ) -> bool:
        return self._schedule_ops.cancel_queued_execution(execution_id, reason, status)

    def cancel_pending_retry_execution(self, execution_id: str, reason: str = "cancelled") -> bool:
        # trinity-enterprise#1480: a scheduled run waiting on its retry.
        return self._schedule_ops.cancel_pending_retry_execution(execution_id, reason)

    def cancel_queued_for_agent(self, agent_name: str, reason: str = "agent_deleted") -> int:
        return self._schedule_ops.cancel_queued_for_agent(agent_name, reason)

    def fail_queued_for_agent(self, agent_name: str, reason: str = "circuit_open") -> int:
        return self._schedule_ops.fail_queued_for_agent(agent_name, reason)

    def fail_all_nonterminal_for_agent(self, agent_name: str, reason: str = "ghost_discarded") -> int:
        return self._schedule_ops.fail_all_nonterminal_for_agent(agent_name, reason)

    def expire_stale_queued(self, max_age_hours: float = 24) -> int:
        return self._schedule_ops.expire_stale_queued(max_age_hours)

    def list_agents_with_queued(self):
        return self._schedule_ops.list_agents_with_queued()

    # =========================================================================
    # Avatar Identity (delegated to db/agents.py) - AVATAR-001
    # =========================================================================

    def set_avatar_identity(self, agent_name: str, prompt: str, updated_at: str):
        return self._agent_ops.set_avatar_identity(agent_name, prompt, updated_at)

    def get_avatar_identity(self, agent_name: str):
        return self._agent_ops.get_avatar_identity(agent_name)

    def clear_avatar_identity(self, agent_name: str):
        return self._agent_ops.clear_avatar_identity(agent_name)

    def get_agents_without_custom_avatar(self):
        return self._agent_ops.get_agents_without_custom_avatar()

    def set_default_avatar(self, agent_name: str, identity_prompt: str, updated_at: str):
        return self._agent_ops.set_default_avatar(agent_name, identity_prompt, updated_at)

    # =========================================================================
    # GitHub PAT (delegated to db/agents.py) - #347
    # =========================================================================

    def get_agent_github_pat(self, agent_name: str):
        return self._agent_ops.get_agent_github_pat(agent_name)

    def set_agent_github_pat(self, agent_name: str, pat: str) -> bool:
        return self._agent_ops.set_agent_github_pat(agent_name, pat)

    def clear_agent_github_pat(self, agent_name: str) -> bool:
        return self._agent_ops.clear_agent_github_pat(agent_name)

    def has_agent_github_pat(self, agent_name: str) -> bool:
        return self._agent_ops.has_agent_github_pat(agent_name)

    # =========================================================================
    # Voice System Prompt (delegated to db/agents.py) - VOICE-005
    # =========================================================================

    def get_voice_system_prompt(self, agent_name: str):
        return self._agent_ops.get_voice_system_prompt(agent_name)

    def set_voice_system_prompt(self, agent_name: str, prompt: str):
        return self._agent_ops.set_voice_system_prompt(agent_name, prompt)

    def get_voice_name(self, agent_name: str):
        return self._agent_ops.get_voice_name(agent_name)

    def set_voice_name(self, agent_name: str, voice_name):
        return self._agent_ops.set_voice_name(agent_name, voice_name)
    def get_public_channel_system_prompt(self, agent_name: str):
        return self._agent_ops.get_public_channel_system_prompt(agent_name)

    def set_public_channel_system_prompt(self, agent_name: str, prompt):
        return self._agent_ops.set_public_channel_system_prompt(agent_name, prompt)

    def get_public_channel_model(self, agent_name: str):
        return self._agent_ops.get_public_channel_model(agent_name)

    def set_public_channel_model(self, agent_name: str, model):
        return self._agent_ops.set_public_channel_model(agent_name, model)

    def get_default_model_raw(self, agent_name: str):
        return self._agent_ops.get_default_model_raw(agent_name)

    def get_default_models_raw(self, agent_names):
        return self._agent_ops.get_default_models_raw(agent_names)

    def set_default_model(self, agent_name: str, model):
        return self._agent_ops.set_default_model(agent_name, model)

    def set_default_model_if(self, agent_name: str, expected, model):
        return self._agent_ops.set_default_model_if(agent_name, expected, model)

    def get_recorded_runtime(self, agent_name: str):
        return self._agent_ops.get_recorded_runtime(agent_name)

    def set_recorded_runtime(self, agent_name: str, runtime: str, model: str, *, only_if_blank: bool = False):
        return self._agent_ops.set_recorded_runtime(agent_name, runtime, model, only_if_blank=only_if_blank)

    def list_agents_without_recorded_runtime(self):
        return self._agent_ops.list_agents_without_recorded_runtime()

    # =========================================================================
    # MCP API Key Management (delegated to db/mcp_keys.py)
    # =========================================================================

    def create_mcp_api_key(self, username: str, key_data: McpApiKeyCreate):
        return self._mcp_key_ops.create_mcp_api_key(username, key_data)

    def create_agent_mcp_api_key(self, agent_name: str, owner_username: str, description: str = None,
                                 scope: str = "agent"):
        return self._mcp_key_ops.create_agent_mcp_api_key(agent_name, owner_username, description, scope)

    def get_agent_mcp_api_key(self, agent_name: str):
        return self._mcp_key_ops.get_agent_mcp_api_key(agent_name)

    def list_active_agent_key_ids(self, agent_name: str, scope: str = "agent"):
        """#1854: ids of the agent's ACTIVE keys of `scope` (rotation capture)."""
        return self._mcp_key_ops.list_active_agent_key_ids(agent_name, scope)

    def delete_superseded_agent_keys(self, agent_name: str, keep_id: str, key_ids, scope: str = "agent"):
        """#1854: DELETE the named superseded rows of `scope` (connector-safe)."""
        return self._mcp_key_ops.delete_superseded_agent_keys(agent_name, keep_id, key_ids, scope)

    def find_mcp_key_by_hash(self, key_hash: str):
        """#1854: metadata-only key lookup by SHA-256 hash (probe + drift predicate)."""
        return self._mcp_key_ops.find_mcp_key_by_hash(key_hash)

    def set_agent_keys_active(self, agent_name: str, active: bool) -> int:
        """#1745: activate/deactivate an agent's per-agent MCP keys."""
        return self._mcp_key_ops.set_agent_keys_active(agent_name, active)

    def deactivate_orphaned_agent_keys(self) -> List[str]:
        """#1745: deactivate per-agent keys whose agent is no longer live;
        returns the agents whose keys were revoked (#4259 skips keys still
        inside the start-up grace window)."""
        return self._mcp_key_ops.deactivate_orphaned_agent_keys()

    def get_agent_name_for_agent_key(self, key_id: str):
        return self._mcp_key_ops.get_agent_name_for_agent_key(key_id)

    def get_mcp_key_scope(self, key_id: str):
        return self._mcp_key_ops.get_mcp_key_scope(key_id)

    def delete_agent_mcp_api_key(self, agent_name: str):
        return self._mcp_key_ops.delete_agent_mcp_api_key(agent_name)

    def validate_mcp_api_key(self, api_key: str, *, track_usage: bool = True):
        return self._mcp_key_ops.validate_mcp_api_key(api_key, track_usage=track_usage)

    def get_mcp_api_key(self, key_id: str, username: str):
        return self._mcp_key_ops.get_mcp_api_key(key_id, username)

    def list_mcp_api_keys(self, username: str):
        return self._mcp_key_ops.list_mcp_api_keys(username)

    def list_all_mcp_api_keys(self):
        return self._mcp_key_ops.list_all_mcp_api_keys()

    def revoke_mcp_api_key(self, key_id: str, username: str):
        return self._mcp_key_ops.revoke_mcp_api_key(key_id, username)

    def delete_mcp_api_key(self, key_id: str, username: str):
        return self._mcp_key_ops.delete_mcp_api_key(key_id, username)

    # =========================================================================
    # Schedule Management (delegated to db/schedules.py)
    # =========================================================================

    def create_schedule(self, agent_name: str, username: str, schedule_data: ScheduleCreate):
        return self._schedule_ops.create_schedule(agent_name, username, schedule_data)

    def get_schedule(self, schedule_id: str):
        return self._schedule_ops.get_schedule(schedule_id)

    def list_agent_schedules(self, agent_name: str):
        return self._schedule_ops.list_agent_schedules(agent_name)

    def get_agent_schedule_names(self, agent_name: str):
        return self._schedule_ops.get_agent_schedule_names(agent_name)

    def get_workspace_delivery_schedules_for_agents(self, agent_names):
        return self._schedule_ops.get_workspace_delivery_schedules_for_agents(agent_names)

    def find_active_schedules_exceeding_timeout(self, agent_name: str, ceiling_seconds: int):
        return self._schedule_ops.find_active_schedules_exceeding_timeout(
            agent_name, ceiling_seconds
        )

    def list_all_enabled_schedules(self):
        return self._schedule_ops.list_all_enabled_schedules()

    def list_all_disabled_schedules(self):
        return self._schedule_ops.list_all_disabled_schedules()

    def list_all_schedules(self):
        """List all schedules across all agents."""
        return self._schedule_ops.list_all_schedules()

    def update_schedule(self, schedule_id: str, username: str, updates: dict):
        return self._schedule_ops.update_schedule(schedule_id, username, updates)

    def delete_schedule_with_outcome(self, schedule_id: str, username: str, *, as_agent_owner: bool = False):
        return self._schedule_ops.delete_schedule_with_outcome(
            schedule_id, username, as_agent_owner=as_agent_owner)

    def purge_schedule(self, schedule_id: str):
        return self._schedule_ops.purge_schedule(schedule_id)

    def reassign_schedule_creator(self, schedule_id: str, *, new_owner_id: int, expected_owner_id: int,
                                  expected_updated_at, expected: dict, clear_delivery: bool):
        """#4281: the take-over write (`db/schedules/crud.py`)."""
        return self._schedule_ops.reassign_schedule_creator(
            schedule_id, new_owner_id=new_owner_id, expected_owner_id=expected_owner_id,
            expected_updated_at=expected_updated_at, expected=expected, clear_delivery=clear_delivery)

    def find_soft_deleted_schedules_past_retention(self, retention_days: int, limit: int = 5000):
        return self._schedule_ops.find_soft_deleted_schedules_past_retention(retention_days, limit)

    def recover_schedule(self, schedule_id: str):
        return self._schedule_ops.recover_schedule(schedule_id)

    def list_soft_deleted_schedules(self, agent_name=None, limit: int = 200):
        return self._schedule_ops.list_soft_deleted_schedules(agent_name, limit)

    # Webhook token management (WEBHOOK-001, #291)
    def generate_webhook_token(self, schedule_id: str, creator_id=None):
        return self._schedule_ops.generate_webhook_token(schedule_id, creator_id)

    def get_schedule_by_webhook_token(self, token: str):
        return self._schedule_ops.get_schedule_by_webhook_token(token)

    def revoke_webhook_token(self, schedule_id: str):
        return self._schedule_ops.revoke_webhook_token(schedule_id)

    def get_webhook_status(self, schedule_id: str):
        return self._schedule_ops.get_webhook_status(schedule_id)

    def set_webhook_secret(self, schedule_id: str):
        # ent#77: mint/rotate the HMAC signing secret; returns plaintext once.
        return self._schedule_ops.set_webhook_secret(schedule_id)

    def clear_webhook_secret(self, schedule_id: str):
        # ent#77: disable signature auth + drop the stored secret.
        return self._schedule_ops.clear_webhook_secret(schedule_id)

    def set_schedule_email_results(self, schedule_id: str, user_id, *, error=None):
        return self._schedule_ops.set_schedule_email_results(schedule_id, user_id, error=error)

    def record_schedule_email_results_outcome(self, schedule_id: str, error):
        return self._schedule_ops.record_schedule_email_results_outcome(schedule_id, error)

    def set_schedule_enabled(self, schedule_id: str, enabled: bool):
        return self._schedule_ops.set_schedule_enabled(schedule_id, enabled)

    def switch_schedule(self, schedule_id: str, enabled: bool, *, actor_id=None, creator_pin=None):
        return self._schedule_ops.switch_schedule(
            schedule_id, enabled, actor_id=actor_id, creator_pin=creator_pin)

    def update_schedule_run_times(self, schedule_id: str, last_run_at=None, next_run_at=None):
        return self._schedule_ops.update_schedule_run_times(schedule_id, last_run_at, next_run_at)

    def delete_agent_schedules(self, agent_name: str):
        return self._schedule_ops.delete_agent_schedules(agent_name)

    # =========================================================================
    # Schedule Execution Management (delegated to db/schedules.py)
    # =========================================================================

    def create_task_execution(
        self,
        agent_name: str,
        message: str,
        triggered_by: str = "manual",
        fields: Optional[TaskExecutionFields] = None,
        *,
        execution_id: Optional[str] = None,
        schedule_id: Optional[str] = None,
    ):
        """Create an execution record for a manual/API-triggered task (no schedule).
        Optional columns ride `fields` (#1482, `db/write_params.py`).
        `execution_id`: a caller-chosen id (trinity-enterprise#751).
        `schedule_id`: the schedule an approved gated replay belongs to
        (trinity-enterprise#1437); None is the `__manual__` marker."""
        return self._schedule_ops.create_task_execution(
            agent_name, message, triggered_by, fields, execution_id=execution_id,
            schedule_id=schedule_id)

    def get_max_running_chain_depth(self, agent_name: str) -> int:
        """Deepest chain_depth among the agent's running rows, 0 if none (#2806)."""
        return self._schedule_ops.get_max_running_chain_depth(agent_name)

    def has_execution_with_status(self, agent_name: str, statuses, triggered_by=None) -> bool:
        """Whether the agent has a row in one of `statuses`, optionally of one trigger (#4733)."""
        return self._schedule_ops.has_execution_with_status(agent_name, statuses, triggered_by)

    def get_deepest_running_chain_row(self, agent_name: str):
        """The running row that set that depth, for a refusal to name (#4357)."""
        return self._schedule_ops.get_deepest_running_chain_row(agent_name)

    def get_running_turn_attribution(self, agent_name: str, since: Optional[str] = None):
        """Who each of the agent's running turns is for (trinity-enterprise#926);
        with ``since``, also the turns that ended at or after that instant."""
        if since is None:
            return self._schedule_ops.get_running_turn_attribution(agent_name)
        return self._schedule_ops.get_running_turn_attribution(agent_name, since=since)

    def create_schedule_execution(
        self,
        schedule_id: str,
        agent_name: str,
        message: str,
        triggered_by: str = "schedule",
        source: Optional[ExecutionSource] = None,
    ):
        return self._schedule_ops.create_schedule_execution(
            schedule_id, agent_name, message, triggered_by, source)

    def update_execution_status(self, execution_id: str, status: str,
                                result: Optional[ExecutionResult] = None, *, claim_token: str = None):
        """Terminal write; returns the CAS bool unchanged (#1082/#1083). The
        recorded values ride `result` (#1482, `db/write_params.py`)."""
        return self._schedule_ops.update_execution_status(
            execution_id, status, result, claim_token=claim_token)

    def mark_execution_dispatched(self, execution_id: str, async_dispatch: bool = False) -> bool:
        return self._schedule_ops.mark_execution_dispatched(execution_id, async_dispatch)

    def restamp_execution_dispatch(self, execution_id: str) -> bool:
        return self._schedule_ops.restamp_execution_dispatch(execution_id)

    def stamp_model_used_if_null(self, execution_id: str, model) -> bool:
        return self._schedule_ops.stamp_model_used_if_null(execution_id, model)

    def set_run_model(self, execution_id: str, model: str) -> bool:
        """#5389 — the model a turn is sent with, over the one saved on its row."""
        return self._schedule_ops.set_run_model(execution_id, model)

    def get_opencode_run_gaps(self, execution_ids) -> dict:
        """#5389 — which of these runs are an OpenCode agent's and lack a figure."""
        return self._schedule_ops.get_opencode_run_gaps(execution_ids)

    def stamp_execution_channel_context(self, execution_id: str, **kwargs) -> bool:
        """ent#498 — attach a delivery destination to a pre-created row."""
        return self._schedule_ops.stamp_execution_channel_context(execution_id, **kwargs)

    def set_execution_subscription(self, execution_id: str, subscription_id) -> bool:
        """#3470 — re-point a row's SUB-004 attribution to the subscription that served."""
        return self._schedule_ops.set_execution_subscription(execution_id, subscription_id)

    def set_execution_chat_session(self, execution_id: str, chat_session_id: str) -> bool:
        """#3380 — name the /chat thread this turn answers."""
        return self._schedule_ops.set_execution_chat_session(execution_id, chat_session_id)

    def set_execution_script_run(self, execution_id: str, script_run: dict, *,
                                 claim_terminal: bool = False,
                                 unclaimed_only: bool = False) -> bool:
        """#1512 — write the record of a script playbook run (JSON); with
        ``claim_terminal`` only while no terminal stands (one-terminal claim)."""
        return self._schedule_ops.set_execution_script_run(
            execution_id, script_run, claim_terminal=claim_terminal,
            unclaimed_only=unclaimed_only)

    def get_execution_script_run(self, execution_id: str):
        """#1512 — a row's script-run record, or None for a model run."""
        return self._schedule_ops.get_execution_script_run(execution_id)

    def get_execution_chat_session_id(self, execution_id: str):
        """#3380 — the /chat thread a turn answers, or None."""
        return self._schedule_ops.get_execution_chat_session_id(execution_id)

    def list_execution_session_ids(self, agent_name: str):
        return self._schedule_ops.list_execution_session_ids(agent_name)

    def resume_session_belongs_to_user(
        self, agent_name: str, claude_session_id: str, user_id: int
    ) -> bool:
        return self._schedule_ops.resume_session_belongs_to_user(
            agent_name, claude_session_id, user_id
        )

    def get_schedule_executions(self, schedule_id: str, limit: int = 50, *,
                                source_user_id=None, include_unattributed=False,
                                scheduled_runs_for=None):
        return self._schedule_ops.get_schedule_executions(
            schedule_id, limit, source_user_id=source_user_id,
            include_unattributed=include_unattributed, scheduled_runs_for=scheduled_runs_for)

    def get_latest_execution_per_schedule(self, schedule_ids: list):
        return self._schedule_ops.get_latest_execution_per_schedule(schedule_ids)

    def get_agent_executions(self, agent_name: str, limit: int = 50):
        return self._schedule_ops.get_agent_executions(agent_name, limit)

    def get_agent_executions_summary(self, agent_name: str, limit: int = 50, *,
                                     exclude_triggers=None, scope_to_viewer=False,
                                     viewer_email=None, source_user_id=None,
                                     workspace_email=None, scheduled_runs_for=None,
                                     started_by=None, dispatched_with=None):
        """Get execution summaries for list view - excludes large text fields.

        `exclude_triggers` filters before the LIMIT — see the operation's own
        docstring for why a caller must not do that in Python (#2423).

        PERF-001: Task List Performance Optimization
        """
        return self._schedule_ops.get_agent_executions_summary(
            agent_name, limit, exclude_triggers=exclude_triggers,
            scope_to_viewer=scope_to_viewer, viewer_email=viewer_email,
            source_user_id=source_user_id, workspace_email=workspace_email,
            scheduled_runs_for=scheduled_runs_for, started_by=started_by,
            dispatched_with=dispatched_with)

    def get_execution(self, execution_id: str):
        return self._schedule_ops.get_execution(execution_id)

    def get_executions_by_ids(self, execution_ids):
        # #4672: the batch form of `get_execution`.
        return self._schedule_ops.get_executions_by_ids(execution_ids)

    def get_turn_attribution(self, execution_id: str):
        """One execution's rating columns and status (trinity-enterprise#1225)."""
        return self._schedule_ops.get_turn_attribution(execution_id)

    def get_execution_gate_state(self, execution_id: str):
        return self._schedule_ops.get_execution_gate_state(execution_id)

    def get_execution_requester(self, execution_id: str):
        return self._schedule_ops.get_execution_requester(execution_id)

    def backfill_failed_execution_evidence(self, execution_id: str, **evidence) -> bool:
        """Fill the empty evidence columns of a FAILED row (#2887)."""
        return self._schedule_ops.backfill_failed_execution_evidence(execution_id, **evidence)

    def get_execution_failure_stamp(self, execution_id: str):
        """`(status, error, completed_at)` or None — the #3245 liveness read."""
        return self._schedule_ops.get_execution_failure_stamp(execution_id)

    def get_fan_out_executions(self, agent_name: str, fan_out_id: str, limit: int = 200, *,
                               source_user_id=None, started_by=None, dispatched_with=None):
        """Every execution row of one fan-out batch (#2670). `started_by`
        (#4173) adds the legs one turn started to a narrowed read, and
        `dispatched_with` (trinity-enterprise#1844) the legs one agent's key
        dispatched."""
        return self._schedule_ops.get_fan_out_executions(
            agent_name, fan_out_id, limit, source_user_id=source_user_id, started_by=started_by,
            dispatched_with=dispatched_with)

    def get_all_agents_execution_stats(self, hours: int = 24):
        """Get execution statistics for all agents."""
        return self._schedule_ops.get_all_agents_execution_stats(hours)

    def get_all_agents_execution_stats_dual(self):
        """Get execution statistics for all agents with both 24h and 7d windows."""
        return self._schedule_ops.get_all_agents_execution_stats_dual()

    def get_all_agents_schedule_counts(self):
        """Get schedule counts (total and enabled) for all agents."""
        return self._schedule_ops.get_all_agents_schedule_counts()

    def get_fleet_executions(self, agent_names, **kwargs):
        """Cross-fleet execution list (EXEC-022 / Issue #18)."""
        return self._schedule_ops.get_fleet_executions(agent_names, **kwargs)

    def get_running_for_chat(self, chat_id: str):
        """ent#525 — the in-flight rows bound to one Workspace chat (delegated
        children included; see `ScheduleExecutionsMixin.get_running_for_chat`).
        Re-exported here because this facade delegates by name, not by
        `__getattr__` — the ent#277 trap, guarded by
        `tests/unit/test_ent525_portal_work.py::test_the_facade_exposes_every_ledger_read_the_service_makes`."""
        return self._schedule_ops.get_running_for_chat(chat_id)

    def get_running_in_conversation(self, agent_name: str, source_channel: str, chat_id: str):
        """ent#549 — this agent's RUNNING turns in one conversation."""
        return self._schedule_ops.get_running_in_conversation(agent_name, source_channel, chat_id)

    def get_fleet_execution_stats(self, agent_names, hours: int = 24, **own_rows):
        """Aggregate stats for the fleet executions stat cards (EXEC-022 / Issue #18).
        `own_rows` is the ent#875 narrowing (`own_rows_user_id` / `_email` / `_exempt_agents`)."""
        return self._schedule_ops.get_fleet_execution_stats(agent_names, hours, **own_rows)

    def get_fleet_execution_timeline(self, agent_names, group_by: str, hours: int,
                                     split: str = None):
        """Bucketed fleet execution rollups — the time-series sibling of
        :meth:`get_fleet_execution_stats` (ent#326). `split="trigger"` adds the
        per-bucket trigger breakdown the executions tile stacks (ent#96)."""
        return self._schedule_ops.get_fleet_execution_timeline(
            agent_names, group_by, hours, split=split
        )

    def shape_execution_timeline(self, rows, *, group_by: str, hours: int,
                                 split: str = None):
        """Fold/gap-fill the timeline rows (ent#326) — the domain transforms
        live beside the query, not in the router (Invariant #1)."""
        return self._schedule_ops.shape_execution_timeline(
            rows, group_by=group_by, hours=hours, split=split
        )

    def trigger_bucket_order(self):
        """Stack/legend order for trigger buckets (ent#96)."""
        return self._schedule_ops.trigger_bucket_order()

    def count_terminal_executions_by_status(self, hours: int = 24):
        """ent#437 — terminal execution counts by status for the telemetry aggregate."""
        return self._schedule_ops.count_terminal_executions_by_status(hours)

    def first_autonomous_success_at(self):
        """ent#437 — the warm-ask milestone: earliest autonomous SUCCESS, or None."""
        return self._schedule_ops.first_autonomous_success_at()

    # =========================================================================
    # Git Configuration Management (delegated to db/schedules.py)
    # =========================================================================

    def create_git_config(
        self,
        agent_name: str,
        github_repo: str,
        working_branch: str,
        instance_id: str,
        sync_paths=None,
        source_branch: str = "main",
        source_mode: bool = False,
        via_token_provider: bool = False,
    ):
        return self._schedule_ops.create_git_config(
            agent_name, github_repo, working_branch, instance_id, sync_paths,
            source_branch=source_branch, source_mode=source_mode,
            via_token_provider=via_token_provider,
        )

    def get_git_config(self, agent_name: str):
        return self._schedule_ops.get_git_config(agent_name)

    def get_git_config_agent_names_for_repo(self, github_repo: str):
        """trinity-enterprise#93: fork-to-own destination-binding guard."""
        return self._schedule_ops.get_git_config_agent_names_for_repo(github_repo)

    def update_git_sync(self, agent_name: str, commit_sha: str):
        return self._schedule_ops.update_git_sync(agent_name, commit_sha)

    def set_git_sync_enabled(self, agent_name: str, enabled: bool):
        return self._schedule_ops.set_git_sync_enabled(agent_name, enabled)

    # #389 sync health observability
    def set_git_auto_sync_enabled(self, agent_name: str, enabled: bool):
        return self._schedule_ops.set_git_auto_sync_enabled(agent_name, enabled)

    def set_freeze_schedules_if_sync_failing(self, agent_name: str, enabled: bool):
        return self._schedule_ops.set_freeze_schedules_if_sync_failing(agent_name, enabled)

    def get_git_auto_sync_enabled(self, agent_name: str):
        return self._schedule_ops.get_git_auto_sync_enabled(agent_name)

    def set_git_pull_sync_enabled(self, agent_name: str, enabled: bool):
        return self._schedule_ops.set_git_pull_sync_enabled(agent_name, enabled)

    def get_git_pull_sync_enabled(self, agent_name: str):
        return self._schedule_ops.get_git_pull_sync_enabled(agent_name)

    def get_all_git_auto_sync_enabled(self, agent_names=None):
        return self._schedule_ops.get_all_git_auto_sync_enabled(agent_names)

    def get_freeze_schedules_if_sync_failing(self, agent_name: str):
        return self._schedule_ops.get_freeze_schedules_if_sync_failing(agent_name)

    def rebind_git_config(
        self,
        agent_name: str,
        *,
        new_github_repo: str,
        expected_github_repo: str,
        source_branch: str,
    ):
        return self._schedule_ops.rebind_git_config(
            agent_name,
            new_github_repo=new_github_repo,
            expected_github_repo=expected_github_repo,
            source_branch=source_branch,
        )

    def restore_git_config_binding(
        self,
        agent_name: str,
        *,
        github_repo: str,
        source_branch: str,
        auto_sync_enabled: bool,
    ):
        return self._schedule_ops.restore_git_config_binding(
            agent_name,
            github_repo=github_repo,
            source_branch=source_branch,
            auto_sync_enabled=auto_sync_enabled,
        )

    def delete_git_config(self, agent_name: str):
        return self._schedule_ops.delete_git_config(agent_name)

    def list_git_enabled_agents(self):
        return self._schedule_ops.list_git_enabled_agents()

    def find_duplicate_bindings(self):
        """#390 S6: agents sharing (repo, working_branch), excluding source_mode."""
        return self._schedule_ops.find_duplicate_bindings()

    # =========================================================================
    # Sync State Operations (#389 — delegated to db/sync_state.py)
    # =========================================================================

    def get_sync_state(self, agent_name: str):
        return self._sync_state_ops.get(agent_name)

    def list_sync_states(self):
        return self._sync_state_ops.list_all()

    def list_sync_health_rows(self, agent_names=None):
        return self._sync_state_ops.list_health_rows(agent_names)

    def upsert_sync_state(self, agent_name: str, **fields):
        return self._sync_state_ops.upsert(agent_name, **fields)

    def delete_sync_state(self, agent_name: str):
        return self._sync_state_ops.delete(agent_name)

    # =========================================================================
    # Chat Session and Message Operations (delegated to db/chat.py)
    # =========================================================================

    def get_or_create_chat_session(self, agent_name: str, user_id: int, user_email: str, subscription_id: str = None,
                                   connector_record: bool = False):
        return self._chat_ops.get_or_create_chat_session(agent_name, user_id, user_email, subscription_id=subscription_id,
                                                         connector_record=connector_record)

    def add_chat_message(self, session_id: str, agent_name: str, user_id: int, user_email: str,
                         role: str, content: str, fields: Optional[ChatMessageFields] = None):
        return self._chat_ops.add_chat_message(
            session_id, agent_name, user_id, user_email, role, content, fields)

    def get_chat_session(self, session_id: str, connector_record: bool = False):
        return self._chat_ops.get_chat_session(session_id, connector_record=connector_record)

    def find_chat_session_by_message_source(self, agent_name: str, user_id: int, source: str):
        return self._chat_ops.find_chat_session_by_message_source(agent_name, user_id, source)

    def get_chat_messages(self, session_id: str, limit: int = 100, connector_record: bool = False):
        return self._chat_ops.get_chat_messages(session_id, limit, connector_record=connector_record)

    def get_agent_chat_history(self, agent_name: str, user_id: int = None, limit: int = 100):
        return self._chat_ops.get_agent_chat_history(agent_name, user_id, limit)

    def get_agent_chat_sessions(self, agent_name: str, user_id: int = None, status: str = None):
        return self._chat_ops.get_agent_chat_sessions(agent_name, user_id, status)

    def close_chat_session(self, session_id: str):
        return self._chat_ops.close_chat_session(session_id)

    def create_new_chat_session(self, agent_name: str, user_id: int, user_email: str, subscription_id: str = None):
        return self._chat_ops.create_new_chat_session(agent_name, user_id, user_email, subscription_id=subscription_id)

    # #3127: per-session Claude id for pulled /chat turns.
    def get_chat_session_claude_id(self, session_id: str):
        return self._chat_ops.get_chat_session_claude_id(session_id)

    def set_chat_session_claude_id(self, session_id: str, claude_session_id):
        return self._chat_ops.set_chat_session_claude_id(session_id, claude_session_id)

    def clear_chat_session_claude_ids(self, agent_name: str):
        return self._chat_ops.clear_chat_session_claude_ids(agent_name)

    def delete_chat_session(self, session_id: str):
        return self._chat_ops.delete_chat_session(session_id)

    # =========================================================================
    # Agent Session Operations (Session tab — delegated to db/sessions.py)
    # =========================================================================

    def create_session(self, agent_name: str, user_id: int, user_email: str,
                       subscription_id: str = None):
        return self._session_ops.create_session(
            agent_name, user_id, user_email, subscription_id=subscription_id
        )

    def get_session(self, session_id: str):
        return self._session_ops.get_session(session_id)

    def list_sessions(self, agent_name: str, user_id: int = None, status: str = None):
        return self._session_ops.list_sessions(agent_name, user_id=user_id, status=status)

    def delete_session(self, session_id: str):
        return self._session_ops.delete_session(session_id)

    def add_session_message(self, msg: SessionMessageInsert):
        return self._session_ops.add_session_message(msg)

    def get_session_messages(self, session_id: str, limit: int = 100):
        return self._session_ops.get_session_messages(session_id, limit=limit)

    def get_cached_claude_session_id(self, session_id: str):
        return self._session_ops.get_cached_claude_session_id(session_id)

    def update_cached_claude_session_id(self, session_id: str, claude_session_id: str):
        return self._session_ops.update_cached_claude_session_id(session_id, claude_session_id)

    def clear_cached_claude_session_id(self, session_id: str):
        return self._session_ops.clear_cached_claude_session_id(session_id)

    def mark_resume_failure(self, session_id: str):
        return self._session_ops.mark_resume_failure(session_id)

    def mark_resume_success(self, session_id: str):
        return self._session_ops.mark_resume_success(session_id)

    def list_active_claude_session_ids(self, agent_name: str):
        return self._session_ops.list_active_claude_session_ids(agent_name)

    # =========================================================================
    # Activity Stream Methods (delegated to db/activities.py)
    # =========================================================================

    def create_activity(self, activity):
        return self._activity_ops.create_activity(activity)

    def complete_activity(self, activity_id: str, status: str = "completed", details: dict = None, error: str = None,
                          *, completed_at=None):
        """#1804: returns an ``ActivityCloseOutcome`` (tri-state), not a bool.
        ``completed_at`` (#3589): the producer's terminal instant, else now."""
        return self._activity_ops.complete_activity(activity_id, status, details, error,
                                                    completed_at=completed_at)

    def close_open_activities_for_executions(self, execution_ids, status: str = "failed", error: str = None):
        """#1804: batched bulk-sweep close (one transaction, no per-row WS)."""
        return self._activity_ops.close_open_activities_for_executions(execution_ids, status, error)

    def get_activity(self, activity_id: str):
        return self._activity_ops.get_activity(activity_id)

    def get_open_activity_id_for_execution(self, execution_id: str, include_failed: bool = False):
        return self._activity_ops.get_open_activity_id_for_execution(execution_id, include_failed)

    def get_open_companion_activity_ids_for_execution(
        self, execution_id: str, *, extra_ids=(), include_failed: bool = False
    ):
        """#3588: open collaboration / self-task companion ids for an execution."""
        return self._activity_ops.get_open_companion_activity_ids_for_execution(
            execution_id, extra_ids=extra_ids, include_failed=include_failed
        )

    def get_agent_activities(self, agent_name: str, activity_type: str = None, activity_state: str = None, limit: int = 100):
        return self._activity_ops.get_agent_activities(agent_name, activity_type, activity_state, limit)

    def get_activities_in_range(self, start_time: str = None, end_time: str = None, activity_types: list = None, limit: int = 100, agent_names: list = None, *, own_rows_user_id=None, own_rows_exempt_agents=None):
        return self._activity_ops.get_activities_in_range(
            start_time, end_time, activity_types, limit, agent_names,
            own_rows_user_id=own_rows_user_id, own_rows_exempt_agents=own_rows_exempt_agents)

    def get_latest_activity_for_agents(self, agent_names: list):
        return self._activity_ops.get_latest_activity_for_agents(agent_names)

    def get_current_activities(self, agent_name: str):
        return self._activity_ops.get_current_activities(agent_name)

    # =========================================================================
    # Agent Report Methods (#918 — delegated to db/reports.py)
    # =========================================================================

    def create_report(self, agent_name, user_id, report_type, title, payload,
                       display_hint=None, schema_version=1,
                       period_start=None, period_end=None,
                       addressed_to_email=None, portal_session_id=None):
        # Keyword-forwarded for the same reason `get_reports_for_agent` below
        # is (#1539): this facade re-declares the signature, so a parameter
        # added to the ops layer alone never arrives — ent#365 hit exactly that,
        # as a 500 on the first live publish.
        return self._report_ops.create_report(
            agent_name, user_id, report_type, title, payload,
            display_hint=display_hint,
            schema_version=schema_version,
            period_start=period_start,
            period_end=period_end,
            addressed_to_email=addressed_to_email,
            portal_session_id=portal_session_id,
        )

    def get_report(self, report_id: str):
        return self._report_ops.get_report(report_id)

    def get_reports_for_client(self, agent_name: str, client_email: str,
                               portal_session_id: str = None,
                               limit: int = 20, offset: int = 0):
        """ent#365 — reports ADDRESSED to one person (the Workspace question)."""
        return self._report_ops.get_reports_for_client(
            agent_name,
            client_email,
            portal_session_id=portal_session_id,
            limit=limit,
            offset=offset,
        )

    def get_report_for_client(self, report_id: str, client_email: str):
        """ent#365 — one report, only if addressed to this person."""
        return self._report_ops.get_report_for_client(report_id, client_email)

    # =========================================================================
    # Agent canvas (ent#438, delegated to db/canvas.py)
    # =========================================================================

    def list_agent_canvases(self, agent_name: str, audience: str = None):
        return self._canvas_ops.list_canvases(agent_name, audience)

    def get_agent_canvas(self, agent_name: str, canvas_id: str, audience: str = None):
        return self._canvas_ops.get_canvas(agent_name, canvas_id, audience)

    def upsert_agent_canvas(self, agent_name: str, canvas_id: str, **kwargs):
        return self._canvas_ops.upsert_canvas(agent_name, canvas_id, **kwargs)

    def delete_agent_canvas(self, agent_name: str, canvas_id: str) -> bool:
        return self._canvas_ops.delete_canvas(agent_name, canvas_id)

    def delete_agent_canvases(self, agent_name: str, canvas_ids):
        return self._canvas_ops.delete_canvases(agent_name, canvas_ids)

    def count_agent_canvases(self, agent_name: str) -> int:
        return self._canvas_ops.count_canvases(agent_name)

    def set_agent_canvas_pinned(self, agent_name: str, canvas_id: str, pinned: bool) -> bool:
        return self._canvas_ops.set_canvas_pinned(agent_name, canvas_id, pinned)

    # --- canvas share links (ent#554) ---------------------------------------

    def create_canvas_share(self, agent_name: str, canvas_id: str, **kwargs):
        return self._canvas_share_ops.create_share(agent_name, canvas_id, **kwargs)

    def get_canvas_share_by_token(self, token: str):
        return self._canvas_share_ops.get_share_by_token(token)

    def list_canvas_shares(self, agent_name: str, canvas_id: str = None,
                           include_revoked: bool = False):
        return self._canvas_share_ops.list_shares(agent_name, canvas_id, include_revoked)

    def revoke_canvas_share(self, agent_name: str, share_id: str) -> bool:
        return self._canvas_share_ops.revoke_share(agent_name, share_id)

    def record_canvas_share_view(self, share_id: str) -> None:
        return self._canvas_share_ops.record_view(share_id)

    # --- gated-skill requests (trinity-enterprise#751) ------------------------
    # Signatures mirror db/skill_gate_requests.py exactly; a parity test in
    # tests/unit/test_ent751_skill_gate_requests_db.py fails when they drift.

    def create_gate_request(self, **fields):
        return self._skill_gate_request_ops.create_gate_request(**fields)

    def record_self_approved_run(self, *, request_id: str, agent_name: str, skills,
                                 request_text: str, requester_email: str, triggered_by,
                                 dispatched_execution_id: str) -> bool:
        return self._skill_gate_request_ops.record_self_approved_run(
            request_id=request_id, agent_name=agent_name, skills=skills,
            request_text=request_text, requester_email=requester_email,
            triggered_by=triggered_by, dispatched_execution_id=dispatched_execution_id)

    def get_gate_request(self, request_id: str):
        return self._skill_gate_request_ops.get_gate_request(request_id)

    def get_gate_requests(self, request_ids):
        # #4671: the batch form of `get_gate_request`.
        return self._skill_gate_request_ops.get_gate_requests(request_ids)

    def get_gate_request_by_dispatched_execution(self, execution_id: str):
        return self._skill_gate_request_ops.get_gate_request_by_dispatched_execution(execution_id)

    def get_self_approved_runs(self, agent_name: str, execution_ids):
        return self._skill_gate_request_ops.get_self_approved_runs(agent_name, execution_ids)

    def get_gate_requests_by_origin_executions(self, execution_ids):
        return self._skill_gate_request_ops.get_gate_requests_by_origin_executions(execution_ids)

    def attach_gate_ask(self, request_id: str, ask_item_id: str) -> bool:
        return self._skill_gate_request_ops.attach_gate_ask(request_id, ask_item_id)

    def count_pending_gate_requests(self, agent_name: str, requester_key=None) -> int:
        return self._skill_gate_request_ops.count_pending_gate_requests(
            agent_name, requester_key=requester_key)

    def claim_gate_request_for_dispatch(self, request_id: str, execution_id: str) -> bool:
        return self._skill_gate_request_ops.claim_gate_request_for_dispatch(request_id, execution_id)

    def transition_gate_request(self, request_id: str, to_state: str, *, detail=None) -> bool:
        return self._skill_gate_request_ops.transition_gate_request(
            request_id, to_state, detail=detail)

    def correct_gate_request_failure(self, request_id: str) -> bool:
        return self._skill_gate_request_ops.correct_gate_request_failure(request_id)

    def mark_gate_request_notified(self, request_id: str) -> bool:
        return self._skill_gate_request_ops.mark_gate_request_notified(request_id)

    def list_pending_gate_requests(self, agent_name: str):
        return self._skill_gate_request_ops.list_pending_gate_requests(agent_name)

    def list_gate_requests_with_ended_asks(self, limit: int = 200):
        return self._skill_gate_request_ops.list_gate_requests_with_ended_asks(limit)

    def list_gate_requests_ended_unreported(self, limit: int = 200):
        return self._skill_gate_request_ops.list_gate_requests_ended_unreported(limit)

    def list_gate_requests_lost_in_dispatch(self, claimed_before: str, limit: int = 200):
        return self._skill_gate_request_ops.list_gate_requests_lost_in_dispatch(claimed_before, limit)

    def list_gate_requests_dispatched_unrecorded(self, claimed_before: str, limit: int = 200):
        return self._skill_gate_request_ops.list_gate_requests_dispatched_unrecorded(claimed_before, limit)

    def list_gate_requests_failed_now_succeeded(self, *, succeeded_after=None,
                                                succeeded_before=None, limit: int = 200):
        return self._skill_gate_request_ops.list_gate_requests_failed_now_succeeded(
            succeeded_after=succeeded_after, succeeded_before=succeeded_before, limit=limit)

    def list_gate_requests_without_live_ask(self, created_before: str, limit: int = 200):
        return self._skill_gate_request_ops.list_gate_requests_without_live_ask(created_before, limit)

    def last_completed_execution_at(self, agent_name: str):
        return self._canvas_ops.last_completed_execution_at(agent_name)

    # =========================================================================
    # Per-user UI preferences (trinity-enterprise#413, delegated to db/user_preferences.py)
    # =========================================================================

    def get_user_preferences(self, user_id: int):
        return self._user_preference_ops.get_user_preferences(user_id)

    def get_user_preference(self, user_id: int, key: str):
        return self._user_preference_ops.get_user_preference(user_id, key)

    def set_user_preference(self, user_id: int, key: str, value_json: str, *, base_updated_at):
        return self._user_preference_ops.set_user_preference(
            user_id, key, value_json, base_updated_at=base_updated_at
        )

    def delete_user_preference(self, user_id: int, key: str) -> bool:
        return self._user_preference_ops.delete_user_preference(user_id, key)

    def delete_user_preferences(self, user_id: int) -> int:
        return self._user_preference_ops.delete_user_preferences(user_id)

    def get_reports_for_agent(self, agent_name: str, report_type: str = None,
                              hours: int = None, search: str = None,
                              limit: int = 50, offset: int = 0):
        # Keyword-forwarded on purpose: this facade previously passed the tail
        # positionally, so adding `hours`/`search` to the ops signature (#1539)
        # silently rebound `limit`→`hours`. Positional delegation makes every
        # future parameter an ordering hazard.
        return self._report_ops.get_reports_for_agent(
            agent_name,
            report_type=report_type,
            hours=hours,
            search=search,
            limit=limit,
            offset=offset,
        )

    def get_fleet_reports(self, agent_names, report_type: str = None, hours: int = None,
                          search: str = None, limit: int = 50, offset: int = 0):
        return self._report_ops.get_fleet_reports(
            agent_names, report_type, hours, search, limit, offset)

    def get_fleet_report_stats(self, agent_names, report_type: str = None, hours: int = None):
        return self._report_ops.get_fleet_report_stats(agent_names, report_type, hours)

    def delete_report(self, agent_name: str, report_id: str):
        return self._report_ops.delete_report(agent_name, report_id)

    def prune_agent_reports(self, retention_days: int = 90, chunk_size: int = 1000):
        return self._report_ops.prune_agent_reports(retention_days, chunk_size)

    # =========================================================================
    # Local Product-Event Capture Methods (ent#184 — delegated to db/product_events.py)
    # =========================================================================

    def record_product_event(self, installation_id, event_type, event_context=None):
        return self._product_event_ops.record_product_event(
            installation_id, event_type, event_context
        )

    def count_product_events_by_type(self, since=None):
        return self._product_event_ops.count_product_events_by_type(since)

    def list_product_events(self, event_type=None, since=None, limit=1000, offset=0):
        return self._product_event_ops.list_product_events(event_type, since, limit, offset)

    def prune_product_events(self, retention_days, chunk_size=1000):
        return self._product_event_ops.prune_product_events(retention_days, chunk_size)

    # =========================================================================
    # Agent Self-Reminder Methods (#1296 — delegated to db/reminders.py)
    # =========================================================================

    def insert_reminder(self, agent_name, message, fire_at, *, model=None,
                        timeout_seconds=None, allowed_tools=None, owner_id=None,
                        created_by_email=None, source_agent_name=None,
                        source_mcp_key_id=None):
        return self._reminder_ops.insert_reminder(
            agent_name, message, fire_at, model=model,
            timeout_seconds=timeout_seconds, allowed_tools=allowed_tools,
            owner_id=owner_id, created_by_email=created_by_email,
            source_agent_name=source_agent_name, source_mcp_key_id=source_mcp_key_id,
        )

    def list_reminders(self, agent_name, status=None, limit=100, *, owner_id=None):
        return self._reminder_ops.list_reminders(agent_name, status, limit, owner_id=owner_id)

    def get_reminder(self, agent_name, reminder_id):
        return self._reminder_ops.get_reminder(agent_name, reminder_id)

    def count_pending_reminders(self, agent_name):
        return self._reminder_ops.count_pending_reminders(agent_name)

    def count_reminders_created_since(self, agent_name, since_iso):
        return self._reminder_ops.count_reminders_created_since(agent_name, since_iso)

    def cancel_reminder(self, agent_name, reminder_id, *, owner_id=None):
        return self._reminder_ops.cancel_reminder(agent_name, reminder_id, owner_id=owner_id)

    def prune_agent_reminders(self, retention_days: int = 90, chunk_size: int = 1000):
        return self._reminder_ops.prune_agent_reminders(retention_days, chunk_size)

    def count_agent_reminders_candidates(self, retention_days: int, limit: int) -> int:
        """Bounded count of what prune_agent_reminders would delete (#1644)."""
        return self._reminder_ops.count_agent_reminders_candidates(retention_days, limit)

    # =========================================================================
    # Cleanup Operations (for CleanupService)
    # =========================================================================

    def get_running_executions(self):
        """Get all schedule executions currently in 'running' status."""
        return self._schedule_ops.get_running_executions()

    def mark_stale_executions_failed(self, timeout_minutes: int = 30, agent_timeouts=None, buffer_seconds: int = 0, collect_failed=None):
        """Mark executions stuck in 'running' past threshold as failed.

        #1714: pass a list as ``collect_failed`` to also receive CAS-won
        ``(execution_id, agent_name)`` tuples for completion-event emission.
        """
        return self._schedule_ops.mark_stale_executions_failed(
            timeout_minutes, agent_timeouts=agent_timeouts, buffer_seconds=buffer_seconds,
            collect_failed=collect_failed,
        )

    def mark_no_session_executions_failed(self, timeout_seconds: int = 60, collect_failed=None):
        """Mark running executions with no claude_session_id as failed (Issue #106).

        #1714: ``collect_failed`` list receives CAS-won ``(execution_id,
        agent_name)`` tuples for completion-event emission.
        """
        return self._schedule_ops.mark_no_session_executions_failed(
            timeout_seconds, collect_failed=collect_failed
        )

    def has_task_terminal_subscribers(self) -> bool:
        """#1714: is any enabled subscription listening for agent.task.completed/
        failed? Cheap gate so a bulk sweep with no subscribers costs nothing."""
        from services.event_dispatch_service import TASK_COMPLETED_EVENT, TASK_FAILED_EVENT
        return self._event_subscription_ops.has_enabled_subscriptions_for_types(
            [TASK_COMPLETED_EVENT, TASK_FAILED_EVENT]
        )

    def fail_stale_slot_execution(self, execution_id: str, error: str) -> bool:
        """Mark a running execution as failed when its slot is reclaimed (#219)."""
        return self._schedule_ops.fail_stale_slot_execution(execution_id, error)

    def finalize_orphaned_skipped_executions(self):
        """Finalize skipped executions missing completed_at (Issue #106)."""
        return self._schedule_ops.finalize_orphaned_skipped_executions()

    def prune_execution_logs(self, retention_days: int, chunk_size: int = 500) -> int:
        """Null execution_log on terminal executions older than retention_days (#772)."""
        return self._schedule_ops.prune_execution_logs(retention_days, chunk_size)

    def prune_execution_rows(self, retention_days: int, chunk_size: int = 500) -> int:
        """Delete terminal schedule_executions rows older than retention_days (#772)."""
        return self._schedule_ops.prune_execution_rows(retention_days, chunk_size)

    def resummarize_legacy_tool_calls(self, chunk_size: int = 200, max_rows: int = 2000) -> int:
        """#1741: rewrite legacy raw-transcript `tool_calls` blobs to the summary shape."""
        return self._schedule_ops.resummarize_legacy_tool_calls(chunk_size, max_rows)

    def scrub_terminal_backlog_metadata(self, chunk_size: int = 500) -> int:
        """NULL backlog_metadata on authoritative-terminal executions (#1449 PII scrub)."""
        return self._schedule_ops.scrub_terminal_backlog_metadata(chunk_size)

    # --- #1644 blast-radius counts (bounded; share each prune's predicate) ---

    def count_execution_log_candidates(self, retention_days: int, limit: int) -> int:
        """Bounded count of what prune_execution_logs would null (#1644)."""
        return self._schedule_ops.count_execution_log_candidates(retention_days, limit)

    def count_execution_row_candidates(self, retention_days: int, limit: int) -> int:
        """Bounded count of what prune_execution_rows would delete (#1644)."""
        return self._schedule_ops.count_execution_row_candidates(retention_days, limit)

    def count_soft_deleted_schedules_past_retention(
        self, retention_days: int, limit: int
    ) -> int:
        """Bounded count of schedules the #834 sweep would purge (#1644)."""
        return self._schedule_ops.count_soft_deleted_schedules_past_retention(
            retention_days, limit
        )

    def count_health_check_candidates(self, days: int, limit: int) -> int:
        """Bounded count of what cleanup_old_health_records would delete (#1644)."""
        return self._monitoring_ops.count_health_check_candidates(days, limit)

    def count_agent_reports_candidates(self, retention_days: int, limit: int) -> int:
        """Bounded count of what prune_agent_reports would delete (#1644)."""
        return self._report_ops.count_agent_reports_candidates(retention_days, limit)

    def count_operator_queue_terminal_candidates(
        self, retention_days: int, responded_retention_days: int, limit: int
    ) -> int:
        """Bounded count of what prune_terminal_items would delete (#1644)."""
        return self._operator_queue_ops.count_terminal_candidates(
            retention_days, responded_retention_days, limit
        )

    def count_soft_deleted_agents_past_retention(
        self, retention_days: int, limit: int
    ) -> int:
        """Bounded count of agents the #834 sweep would hard-purge (#1644).

        Each candidate is one agent whose data volumes are destroyed (#1581).
        """
        return self._agent_ops.count_soft_deleted_agents_past_retention(
            retention_days, limit
        )

    def get_running_executions_with_agent_info(self):
        """Get all running executions with schedule timeout info (Issue #129)."""
        return self._schedule_ops.get_running_executions_with_agent_info()

    def mark_execution_failed_by_watchdog(self, execution_id: str, error_message: str) -> bool:
        """Mark a running execution as failed by watchdog with race guard (Issue #129)."""
        return self._schedule_ops.mark_execution_failed_by_watchdog(execution_id, error_message)

    def mark_stale_activities_failed(self, timeout_minutes: int = 30):
        """Mark activities stuck in 'started' past threshold as failed."""
        return self._activity_ops.mark_stale_activities_failed(timeout_minutes)

    # =========================================================================
    # Agent Permissions (delegated to db/permissions.py) - Phase 9.10
    # =========================================================================

    def get_permitted_agents(self, source_agent: str):
        return self._permission_ops.get_permitted_agents(source_agent)

    def get_permission_details(self, source_agent: str):
        return self._permission_ops.get_permission_details(source_agent)

    def is_agent_permitted(self, source_agent: str, target_agent: str):
        return self._permission_ops.is_permitted(source_agent, target_agent)

    def add_agent_permission(self, source_agent: str, target_agent: str, created_by: str):
        return self._permission_ops.add_permission(source_agent, target_agent, created_by)

    def remove_agent_permission(self, source_agent: str, target_agent: str):
        return self._permission_ops.remove_permission(source_agent, target_agent)

    def set_agent_permissions(self, source_agent: str, target_agents: list, created_by: str):
        return self._permission_ops.set_permissions(source_agent, target_agents, created_by)

    def delete_agent_permissions(self, agent_name: str):
        return self._permission_ops.delete_agent_permissions(agent_name)

    def grant_default_permissions(self, agent_name: str, owner_username: str):
        return self._permission_ops.grant_default_permissions(agent_name, owner_username)

    def get_all_permission_edges(self, accessible_agents: set = None):
        return self._permission_ops.get_all_permission_edges(accessible_agents)

    def owner_can_use_edge(self, source_agent: str, target_agent: str, owner_username: str = None):
        # trinity#4577: an edge has an effect only while the source's owner can open the target.
        return self._permission_ops.owner_can_use_edge(source_agent, target_agent, owner_username)

    def owner_usable_targets(self, source_agent: str, target_agents, owner_username: str = None):
        # trinity#4577: the batch form of `owner_can_use_edge`.
        return self._permission_ops.owner_usable_targets(source_agent, target_agents, owner_username)

    def read_owner_usable_targets(self, source_agent: str, target_agents, owner_username: str = None):
        # trinity#5380: the same answer, but a read error raises
        # `db.permissions.OwnerBoundUnreadable` instead of reading as "no".
        return self._permission_ops.read_owner_usable_targets(source_agent, target_agents, owner_username)

    # =========================================================================
    # Shared Folder Configuration (delegated to db/shared_folders.py) - Phase 9.11
    # =========================================================================

    def get_shared_folder_config(self, agent_name: str):
        return self._shared_folder_ops.get_shared_folder_config(agent_name)

    def upsert_shared_folder_config(self, agent_name: str, expose_enabled=None, consume_enabled=None):
        return self._shared_folder_ops.upsert_shared_folder_config(agent_name, expose_enabled, consume_enabled)

    def delete_shared_folder_config(self, agent_name: str):
        return self._shared_folder_ops.delete_shared_folder_config(agent_name)

    def get_agents_exposing_folders(self):
        return self._shared_folder_ops.get_agents_exposing_folders()

    def get_available_shared_folders(self, requesting_agent: str, owner_username: str | None = None):
        return self._shared_folder_ops.get_available_shared_folders(requesting_agent, owner_username)

    def get_consuming_agents(self, source_agent: str):
        return self._shared_folder_ops.get_consuming_agents(source_agent)

    @staticmethod
    def get_shared_volume_name(agent_name: str):
        return SharedFolderOperations.get_shared_volume_name(agent_name)

    @staticmethod
    def get_shared_mount_path(source_agent: str):
        return SharedFolderOperations.get_shared_mount_path(source_agent)

    # =========================================================================
    # System Settings (delegated to db/settings.py)
    # =========================================================================

    def get_setting(self, key: str):
        return self._settings_ops.get_setting(key)

    def get_setting_value(self, key: str, default: str = None):
        return self._settings_ops.get_setting_value(key, default)

    def set_setting(self, key: str, value: str):
        return self._settings_ops.set_setting(key, value)

    def insert_setting_if_absent(self, key: str, value: str) -> bool:
        """Write-once setting insert; True when a row was written (#2380)."""
        return self._settings_ops.insert_setting_if_absent(key, value)

    def delete_setting(self, key: str):
        return self._settings_ops.delete_setting(key)

    def update_settings_together(self, keys, decide):
        """Read, decide and write a set of settings as one serialized step (ent#1421)."""
        return self._settings_ops.update_settings_together(keys, decide)

    def get_all_settings(self):
        return self._settings_ops.get_all_settings()

    def get_settings_dict(self):
        return self._settings_ops.get_settings_dict()

    # =========================================================================
    # Public Agent Links (delegated to db/public_links.py) - Phase 12.2
    # =========================================================================

    def create_public_link(self, agent_name: str, created_by: str, name: str = None,
                           expires_at: str = None, link_type: str = "chat"):
        return self._public_link_ops.create_public_link(agent_name, created_by, name, expires_at, link_type)

    def get_public_link(self, link_id: str):
        return self._public_link_ops.get_public_link(link_id)

    def get_public_link_by_token(self, token: str):
        return self._public_link_ops.get_public_link_by_token(token)

    def list_agent_public_links(self, agent_name: str):
        return self._public_link_ops.list_agent_public_links(agent_name)

    def update_public_link(self, link_id: str, name: str = None, enabled: bool = None,
                           expires_at: str = None, clear_expiry: bool = False):
        return self._public_link_ops.update_public_link(
            link_id, name, enabled, expires_at, clear_expiry=clear_expiry)

    def delete_public_link(self, link_id: str):
        return self._public_link_ops.delete_public_link(link_id)

    def delete_agent_public_links(self, agent_name: str):
        return self._public_link_ops.delete_agent_public_links(agent_name)

    def is_public_link_valid(self, token: str):
        return self._public_link_ops.is_link_valid(token)

    # Email verification methods
    def create_verification(self, link_id: str, email: str, expiry_minutes: int = 10):
        return self._public_link_ops.create_verification(link_id, email, expiry_minutes)

    def verify_code(self, link_id: str, email: str, code: str, session_hours: int = 24):
        return self._public_link_ops.verify_code(link_id, email, code, session_hours)

    def validate_session(self, link_id: str, session_token: str):
        return self._public_link_ops.validate_session(link_id, session_token)

    def count_recent_verification_requests(self, email: str, minutes: int = 10):
        return self._public_link_ops.count_recent_verification_requests(email, minutes)

    # Usage tracking methods
    def record_public_link_usage(self, link_id: str, email: str = None, ip_address: str = None):
        return self._public_link_ops.record_usage(link_id, email, ip_address)

    def get_public_link_usage_stats(self, link_id: str):
        return self._public_link_ops.get_link_usage_stats(link_id)

    def count_recent_messages_by_ip(self, ip_address: str, minutes: int = 1):
        return self._public_link_ops.count_recent_messages_by_ip(ip_address, minutes)

    def count_recent_messages_by_token(self, link_id: str, minutes: int = 1):
        return self._public_link_ops.count_recent_messages_by_token(link_id, minutes)

    # =========================================================================
    # Email Authentication (delegated to db/email_auth.py) - Phase 12.4
    # =========================================================================

    def is_email_whitelisted(self, email: str):
        return self._email_auth_ops.is_email_whitelisted(email)

    def add_to_whitelist(self, email: str, added_by: str, source: str, *, default_role: str):
        return self._email_auth_ops.add_to_whitelist(
            email, added_by, source, default_role=default_role
        )

    def get_whitelist_default_role(self, email: str):
        return self._email_auth_ops.get_whitelist_default_role(email)

    def cap_whitelist_default_role(self, email: str, role: str):
        return self._email_auth_ops.cap_whitelist_default_role(email, role)

    def remove_from_whitelist(self, email: str):
        return self._email_auth_ops.remove_from_whitelist(email)

    def list_whitelist(self, limit: int = 100):
        return self._email_auth_ops.list_whitelist(limit)

    def create_login_code(self, email: str, expiry_minutes: int = 10, purpose=None):
        return self._email_auth_ops.create_login_code(email, expiry_minutes, purpose=purpose)

    def is_email_account_suspended(self, email: str) -> bool:
        return self._user_ops.is_email_account_suspended(email)

    def verify_login_code(self, email: str, code: str, purpose=None):
        return self._email_auth_ops.verify_login_code(email, code, purpose=purpose)

    def count_recent_code_requests(self, email: str, minutes: int = 10):
        return self._email_auth_ops.count_recent_code_requests(email, minutes)

    def count_recent_codes_for_purpose(self, purpose: str, minutes: int = 10):
        return self._email_auth_ops.count_recent_codes_for_purpose(purpose, minutes)

    def cleanup_old_codes(self, days: int = 1):
        return self._email_auth_ops.cleanup_old_codes(days)

    def get_or_create_email_user(self, email: str):
        return self._email_auth_ops.get_or_create_email_user(email)

    def get_or_make_plain_email_user(self, email: str):
        return self._email_auth_ops.get_or_make_plain_email_user(email)

    # =========================================================================
    # Agent Skills (delegated to db/skills.py) - Skills Management System
    # =========================================================================

    def get_agent_skills(self, agent_name: str):
        return self._skills_ops.get_agent_skills(agent_name)

    def get_agent_skill_names(self, agent_name: str):
        return self._skills_ops.get_agent_skill_names(agent_name)

    def assign_skill(self, agent_name: str, skill_name: str, assigned_by: str,
                     source_id: str = None, assigned_by_agent: str = None):
        return self._skills_ops.assign_skill(
            agent_name, skill_name, assigned_by, source_id, assigned_by_agent
        )

    def unassign_skill(self, agent_name: str, skill_name: str):
        return self._skills_ops.unassign_skill(agent_name, skill_name)

    def set_agent_skills(self, agent_name: str, skill_names: list, assigned_by: str,
                         source_ids: dict = None, assigned_by_agent: str = None,
                         set_resolver=None, result: dict = None):
        return self._skills_ops.set_agent_skills(
            agent_name, skill_names, assigned_by, source_ids, assigned_by_agent,
            set_resolver, result,
        )

    # ent#530 — skill sets (delegated to db/skill_sets.py)
    def list_agent_skill_sets(self, agent_name: str):
        return self._skill_sets_ops.list_agent_sets(agent_name)

    def agent_skill_set_names(self, agent_name: str):
        return self._skill_sets_ops.agent_set_names(agent_name)

    def assign_skill_set(self, agent_name, set_name, source_id, assigned_by, assigned_by_agent, resolved):
        return self._skill_sets_ops.assign_set(agent_name, set_name, source_id, assigned_by,
                                               assigned_by_agent, resolved)

    def unassign_skill_set(self, agent_name, set_name, resolved, assigned_by):
        return self._skill_sets_ops.unassign_set(agent_name, set_name, resolved, assigned_by)

    def reconcile_skill_sets(self, agent_name, resolved):
        return self._skill_sets_ops.reconcile(agent_name, resolved)

    def replace_skill_sets(self, agent_name, set_names, source_ids, assigned_by, assigned_by_agent, resolved):
        return self._skill_sets_ops.replace_sets(agent_name, set_names, source_ids, assigned_by,
                                                 assigned_by_agent, resolved)

    def set_skill_individual(self, agent_name, skill_name, individual):
        return self._skill_sets_ops.set_individual(agent_name, skill_name, individual)

    def delete_agent_skills(self, agent_name: str):
        return self._skills_ops.delete_agent_skills(agent_name)

    def set_skill_delivery_status(self, agent_name: str, conflicted: list, resolved: list):
        # #2914: the inject path's per-row verdict (`conflict` / cleared).
        return self._skills_ops.set_skill_delivery_status(agent_name, conflicted, resolved)
    # =========================================================================
    # Per-skill grants over an edge (delegated to db/peer_skill_grants.py) — ent#662
    def granted_peer_skills(self, caller_agent: str, target_agent: str):
        return self._peer_skill_grant_ops.granted_peer_skills(caller_agent, target_agent)

    def list_peer_skill_grants(self, caller_agent: str):
        return self._peer_skill_grant_ops.list_peer_skill_grants(caller_agent)

    def grant_peer_skill(self, caller_agent: str, target_agent: str, skill_name: str, granted_by: str):
        return self._peer_skill_grant_ops.grant_peer_skill(caller_agent, target_agent, skill_name, granted_by)

    def revoke_peer_skill(self, caller_agent: str, target_agent: str, skill_name: str):
        return self._peer_skill_grant_ops.revoke_peer_skill(caller_agent, target_agent, skill_name)

    def recent_peer_messages(self, caller_agent: str, target_agent: str, since: str, limit: int = 500):
        return self._peer_skill_grant_ops.recent_peer_messages(caller_agent, target_agent, since, limit)

    def recent_in_container_peer_refusals(self, since: str, limit: int = 2000):
        return self._peer_skill_grant_ops.recent_in_container_peer_refusals(since, limit)

    def delete_agent_peer_skill_grants(self, agent_name: str):
        return self._peer_skill_grant_ops.delete_agent_peer_skill_grants(agent_name)

    # Agent capability grants (delegated to db/capability_grants.py) — ent#596
    def agent_has_capability(self, agent_name: str, capability: str) -> bool:
        return self._capability_grant_ops.agent_has_capability(agent_name, capability)

    def list_capability_holders(self, capability: str):
        return self._capability_grant_ops.list_capability_holders(capability)

    def grant_agent_capability(self, agent_name: str, capability: str, granted_by: str) -> bool:
        return self._capability_grant_ops.grant_agent_capability(agent_name, capability, granted_by)

    def list_agent_capabilities(self, agent_name: str):
        # ent#164: one agent's grants, for its Settings (ent#756)
        return self._capability_grant_ops.list_agent_capabilities(agent_name)

    def revoke_agent_capability(self, agent_name: str, capability: str) -> bool:
        return self._capability_grant_ops.revoke_agent_capability(agent_name, capability)

    def delete_agent_capability_grants(self, agent_name: str) -> int:
        return self._capability_grant_ops.delete_agent_capability_grants(agent_name)

    # =========================================================================
    # Skill gate map (delegated to db/skill_gates.py) — trinity-enterprise#753
    def list_agent_skill_gates(self, agent_name: str):
        return self._skill_gate_ops.list_agent_skill_gates(agent_name)

    def write_skill_gate(self, agent_name: str, skill_name: str, *, changes, origin: str,
                         set_by: str, set_by_agent):
        return self._skill_gate_ops.write_skill_gate(
            agent_name, skill_name, changes=changes, origin=origin, set_by=set_by,
            set_by_agent=set_by_agent)

    def clear_skill_gate(self, agent_name: str, skill_name: str, *, set_by: str, set_by_agent,
                         recommended):
        return self._skill_gate_ops.clear_skill_gate(
            agent_name, skill_name, set_by=set_by, set_by_agent=set_by_agent,
            recommended=recommended)

    def reconcile_library_skill_gates(self, agent_name: str, recommended, *, set_by: str, may_drop):
        return self._skill_gate_ops.reconcile_library_skill_gates(
            agent_name, recommended, set_by=set_by, may_drop=may_drop)

    def drop_unassigned_skill_gates(self, agent_name: str, names, *, keep=()):
        return self._skill_gate_ops.drop_unassigned_skill_gates(agent_name, names, keep=keep)

    # Role readiness (delegated to db/role_readiness.py) — ent#527 / #663
    # =========================================================================

    def get_agent_role_readiness(self, agent_name: str):
        return self._role_readiness_ops.get_role_readiness(agent_name)

    def set_agent_role_readiness(self, agent_name: str, status: str, changed_by: str):
        return self._role_readiness_ops.set_role_readiness(agent_name, status, changed_by)

    def get_role_readiness_for_agents(self, agent_names):
        return self._role_readiness_ops.get_role_readiness_for_agents(agent_names)

    # Seat decisions (delegated to db/seat_decisions.py) — ent#638 / R25.
    # Explicit signatures on purpose (learnings 2026-09-01: a kwarg the mixin
    # gains must land here too); parity pinned by test_ent638_seat_decisions.
    def insert_seat_decision(self, values: dict) -> dict:
        return self._seat_decision_ops.insert_seat_decision(values)

    def get_seat_decision(self, agent_name: str, decision_id: str) -> Optional[dict]:
        return self._seat_decision_ops.get_seat_decision(agent_name, decision_id)

    def list_seat_decisions(self, agent_name: str, seat_email: Optional[str] = None, *, limit: int = 500) -> List[dict]:
        return self._seat_decision_ops.list_seat_decisions(agent_name, seat_email, limit=limit)

    def list_seat_decision_seats(self, agent_name: str, *, limit: int = 50) -> List[str]:
        return self._seat_decision_ops.list_seat_decision_seats(agent_name, limit=limit)

    def supersede_seat_decision(self, agent_name: str, old_id: str, values: dict) -> Optional[dict]:
        return self._seat_decision_ops.supersede_seat_decision(agent_name, old_id, values)

    def set_seat_decision_status(self, agent_name: str, decision_id: str, status: str, *, reason: Optional[str], by: str) -> bool:
        return self._seat_decision_ops.set_seat_decision_status(agent_name, decision_id, status, reason=reason, by=by)

    def reconfirm_seat_decision(self, agent_name: str, decision_id: str, review_by: str) -> bool:
        return self._seat_decision_ops.reconfirm_seat_decision(agent_name, decision_id, review_by)

    # Autonomy dial (delegated to db/seat_ask_class_state.py) — ent#641 / P12.
    # Explicit signatures (learnings 2026-09-01); parity pinned by the test.
    def list_seat_ask_class_states(self, agent_name: str, seat_email: str) -> List[dict]:
        return self._seat_ask_class_ops.list_seat_ask_class_states(agent_name, seat_email)

    def get_seat_ask_class_state(self, agent_name: str, seat_email: str, ask_class: str) -> Optional[dict]:
        return self._seat_ask_class_ops.get_seat_ask_class_state(agent_name, seat_email, ask_class)

    def upsert_seat_ask_class_state(self, *, agent_name: str, seat_email: str, ask_class: str, state: str,
                                    blocked_by: List[str], evidence: dict, evidence_hash: str,
                                    evidence_expires_at: Optional[str], previous_hash: Optional[str] = None) -> bool:
        return self._seat_ask_class_ops.upsert_seat_ask_class_state(
            agent_name=agent_name, seat_email=seat_email, ask_class=ask_class, state=state,
            blocked_by=blocked_by, evidence=evidence, evidence_hash=evidence_hash,
            evidence_expires_at=evidence_expires_at, previous_hash=previous_hash)

    def set_seat_ask_class_hold(self, *, agent_name: str, seat_email: str, ask_class: str,
                                held: bool, by: str) -> dict:
        return self._seat_ask_class_ops.set_seat_ask_class_hold(
            agent_name=agent_name, seat_email=seat_email, ask_class=ask_class, held=held, by=by)

    def set_seat_ask_class_guard(self, *, agent_name: str, seat_email: str, ask_class: str,
                                 guard_metric: str) -> bool:
        return self._seat_ask_class_ops.set_seat_ask_class_guard(
            agent_name=agent_name, seat_email=seat_email, ask_class=ask_class, guard_metric=guard_metric)

    def is_skill_assigned(self, agent_name: str, skill_name: str):
        return self._skills_ops.is_skill_assigned(agent_name, skill_name)

    def get_agents_with_skill(self, skill_name: str):
        return self._skills_ops.get_agents_with_skill(skill_name)

    def get_all_skill_assignments(self):
        return self._skills_ops.get_all_skill_assignments()

    def get_assignable_agents(self, owner_username):
        return self._skills_ops.get_assignable_agents(owner_username)

    # =========================================================================
    # Skill Sources (delegated to db/skill_sources.py) — ent#237 multi-source
    # =========================================================================

    def list_skill_sources(self, enabled_only: bool = False):
        return self._skill_sources_ops.list_sources(enabled_only)

    def get_skill_source(self, source_id: str):
        return self._skill_sources_ops.get_source(source_id)

    def get_default_skill_source(self):
        return self._skill_sources_ops.get_default_source()

    def count_skill_sources(self):
        return self._skill_sources_ops.count_sources()

    def create_skill_source(self, **kwargs):
        return self._skill_sources_ops.create_source(**kwargs)

    def update_skill_source(self, source_id: str, **fields):
        return self._skill_sources_ops.update_source(source_id, **fields)

    def follow_skill_source_pin(self, source_id: str, **kwargs):
        return self._skill_sources_ops.follow_bundled_pin(source_id, **kwargs)

    def delete_skill_source(self, source_id: str):
        return self._skill_sources_ops.delete_source(source_id)

    def record_skill_source_sync(self, source_id: str, **kwargs):
        return self._skill_sources_ops.record_sync(source_id, **kwargs)

    # =========================================================================
    # Public Chat Sessions (delegated to db/public_chat.py) - Phase 12.2.5
    # =========================================================================

    def get_or_create_public_chat_session(
        self, link_id: str, session_identifier: str, identifier_type: str,
        reclaim_identifier: bool = False,
    ):
        return self._public_chat_ops.get_or_create_session(
            link_id, session_identifier, identifier_type, reclaim_identifier=reclaim_identifier
        )

    def get_public_chat_session_by_identifier(self, link_id: str, session_identifier: str, identifier_type: str):
        return self._public_chat_ops.get_session_by_identifier(link_id, session_identifier, identifier_type)

    def get_public_chat_session(self, session_id: str):
        return self._public_chat_ops.get_session(session_id)

    def add_public_chat_message(
        self,
        session_id: str,
        role: str,
        content: str,
        cost: float = None,
        sender_email: str = None,
        sender_label: str = None,
        gate_hold: str = None,
    ):
        return self._public_chat_ops.add_message(
            session_id, role, content, cost,
            sender_email=sender_email, sender_label=sender_label, gate_hold=gate_hold,
        )

    def get_public_chat_messages(self, session_id: str, limit: int = 20, sender_email: str = None,
                                 include_held: bool = False):
        return self._public_chat_ops.get_session_messages(
            session_id, limit, sender_email=sender_email, include_held=include_held)

    def get_recent_public_chat_messages(
        self, session_id: str, limit: int = 20, sender_email: str = None, since: str = None,
        include_held: bool = False,
    ):
        # trinity#3402: rows the skill gate stopped are left out unless asked for.
        return self._public_chat_ops.get_recent_messages(
            session_id, limit, sender_email=sender_email, since=since, include_held=include_held,
        )

    def mark_public_chat_messages_held(self, message_ids: list, gate_hold: str) -> int:
        # trinity#3402: a held / refused turn and its notice are never replayed.
        return self._public_chat_ops.mark_messages_held(message_ids, gate_hold)

    def prune_public_chat_session(self, session_id: str, keep: int) -> int:
        # ent#600: bound a Telegram group session that records every visible message.
        return self._public_chat_ops.prune_session(session_id, keep)

    def clear_public_chat_session(self, session_id: str):
        return self._public_chat_ops.clear_session(session_id)

    def clear_public_chat_sessions_by_identifier(
        self, agent_name: str, channel: str, session_identifier: str,
    ) -> int:
        # ent#600: a Telegram group's sessions (the chat + its forum topics).
        return self._public_chat_ops.clear_sessions_by_identifier(
            agent_name, channel, session_identifier,
        )

    def build_public_chat_context(self, session_id: str, new_message: str, max_turns: int = 10):
        return self._public_chat_ops.build_context_prompt(session_id, new_message, max_turns)

    def delete_public_link_sessions(self, link_id: str):
        return self._public_chat_ops.delete_link_sessions(link_id)

    # Public User Memory (MEM-001 + #895 split storage)
    # --- Behavioral evaluations (ent#206) — referee surface ---------------
    def create_agent_evaluation(self, agent_name, **kw):
        return self._evaluation_ops.create_evaluation(agent_name, **kw)

    def get_agent_evaluation(self, eval_id):
        return self._evaluation_ops.get_evaluation(eval_id)

    # ent#366 — Workspace ratings. Keyword-forwarded: this facade re-declares
    # signatures, so a parameter added only at the ops layer never arrives (the
    # `create_report` lesson, hit as a 500 on the first live publish).
    def upsert_workspace_rating(self, agent_name, *, evaluator, target_kind,
                                target_id, quality, comment=None, execution_id=None):
        return self._evaluation_ops.upsert_workspace_rating(
            agent_name, evaluator=evaluator, target_kind=target_kind,
            target_id=target_id, quality=quality, comment=comment,
            execution_id=execution_id,
        )

    def get_workspace_rating(self, evaluator, target_kind, target_id):
        return self._evaluation_ops.get_workspace_rating(evaluator, target_kind, target_id)

    def list_workspace_ratings_for_targets(self, evaluator, target_kind, target_ids):
        return self._evaluation_ops.list_workspace_ratings_for_targets(
            evaluator, target_kind, target_ids)

    def workspace_rating_tally(self, agent_name):
        return self._evaluation_ops.workspace_rating_tally(agent_name)

    def latest_negative_seat_rating(self, agent_name: str, evaluators: list, since: str):
        """ent#641 — the seat's most recent thumbs-down on this agent in a window."""
        return self._evaluation_ops.latest_negative_seat_rating(agent_name, evaluators, since)

    def list_agent_evaluations(self, agent_name, limit=50):
        return self._evaluation_ops.list_evaluations_for_agent(agent_name, limit)

    def list_fleet_evaluations(self, agent_names, limit=100):
        return self._evaluation_ops.list_evaluations_for_agents(agent_names, limit)

    def latest_evaluation_for_execution(self, execution_id):
        return self._evaluation_ops.latest_for_execution(execution_id)

    def get_or_create_public_user_memory(self, agent_name: str, user_email: str) -> dict:
        return self._public_link_ops.get_or_create_user_memory(agent_name, user_email)

    def increment_public_user_memory_count(self, agent_name: str, user_email: str) -> int:
        return self._public_link_ops.increment_message_count(agent_name, user_email)

    def get_public_user_memory_agent_notes(self, agent_name: str, user_email: str) -> str:
        return self._public_link_ops.get_user_memory_agent_notes(agent_name, user_email)

    def get_public_user_memory(self, agent_name: str, user_email: str):
        # ent#962: a read that never creates the row (the owner's view).
        return self._public_link_ops.get_user_memory(agent_name, user_email)

    def update_public_user_memory_conversation_summary(
        self, agent_name: str, user_email: str, conversation_summary: str,
        *, expected_previous: str = None,
    ) -> bool:
        return self._public_link_ops.update_user_memory_conversation_summary(
            agent_name, user_email, conversation_summary, expected_previous=expected_previous
        )

    # ent#637: the write boundary records history; the person reads + undoes it.
    def write_public_user_memory_agent_notes(
        self, agent_name: str, user_email: str, agent_notes: str, *,
        execution_id: str = None, triggered_by: str = "", schedule_id: str = None,
    ) -> dict:
        return self._public_link_ops.write_user_memory_agent_notes(
            agent_name, user_email, agent_notes,
            execution_id=execution_id, triggered_by=triggered_by, schedule_id=schedule_id,
        )

    # ------------------------------------------------------------------
    # Retrieval memory facts (trinity-enterprise#1022, MEM-002)
    # ------------------------------------------------------------------

    def get_memory_opt_out(self, agent_name: str) -> bool:
        return self._agent_ops.get_memory_opt_out(agent_name)

    def set_memory_opt_out(self, agent_name: str, opt_out: bool) -> bool:
        return self._agent_ops.set_memory_opt_out(agent_name, opt_out)

    def insert_memory_fact(self, **kwargs):
        return self._memory_fact_ops.insert_memory_fact(**kwargs)

    def list_memory_facts(self, agent_name: str, user_email: str, **kwargs):
        return self._memory_fact_ops.list_memory_facts(agent_name, user_email, **kwargs)

    def memory_scope_fingerprint(self, agent_name: str, user_email: str):
        return self._memory_fact_ops.memory_scope_fingerprint(agent_name, user_email)

    def update_memory_fact_text(self, fact_id: str, agent_name: str, **kwargs) -> bool:
        return self._memory_fact_ops.update_memory_fact_text(fact_id, agent_name, **kwargs)

    def soft_delete_memory_fact(self, fact_id: str, agent_name: str, *, deleted_by: str, execution_id=None) -> bool:
        return self._memory_fact_ops.soft_delete_memory_fact(fact_id, agent_name, deleted_by=deleted_by, execution_id=execution_id)

    def mark_memory_facts_recalled(self, fact_ids, *, agent_name: str) -> None:
        return self._memory_fact_ops.mark_memory_facts_recalled(fact_ids, agent_name=agent_name)

    def prune_memory_scope(self, agent_name: str, user_email: str, *, cap: int) -> int:
        return self._memory_fact_ops.prune_memory_scope(agent_name, user_email, cap=cap)

    def count_memory_retains_since(self, agent_name: str, since_iso: str) -> int:
        return self._memory_fact_ops.count_memory_retains_since(agent_name, since_iso)

    def memory_fact_stats(self, agent_name=None) -> dict:
        return self._memory_fact_ops.memory_fact_stats(agent_name)

    def insert_memory_fact_events(self, rows) -> int:
        return self._memory_fact_ops.insert_memory_fact_events(rows)

    def list_memory_fact_events(self, agent_name: str, **kwargs):
        return self._memory_fact_ops.list_memory_fact_events(agent_name, **kwargs)

    def prune_memory_fact_events(self, agent_name: str, *, before_iso: str) -> int:
        return self._memory_fact_ops.prune_memory_fact_events(agent_name, before_iso=before_iso)

    def list_public_user_memory_writes(self, agent_name: str, user_email: str, limit: int = 20, **kwargs) -> list:
        # ent#962: `before=` (keyset cursor) and `section=` (default `notes`).
        return self._public_link_ops.list_user_memory_writes(agent_name, user_email, limit, **kwargs)

    def latest_open_public_user_memory_writes(self, agent_name: str, user_email: str) -> dict:
        return self._public_link_ops.latest_open_user_memory_writes(agent_name, user_email)

    def undo_public_user_memory_write(
        self, agent_name: str, user_email: str, write_id: str, *, undone_by: str, section: str = None
    ) -> str:
        return self._public_link_ops.undo_user_memory_write(
            agent_name, user_email, write_id, undone_by=undone_by, section=section
        )

    def list_public_user_memory_people(self, agent_name: str, *, limit: int = 50, offset: int = 0) -> dict:
        # ent#962: everyone with memory on the agent, for the owner's view.
        return self._public_link_ops.list_user_memory_people(agent_name, limit=limit, offset=offset)

    # =========================================================================
    # Agent Tags (delegated to db/tags.py) - ORG-001
    # =========================================================================

    def get_agent_tags(self, agent_name: str):
        return self._tag_ops.get_agent_tags(agent_name)

    def set_agent_tags(self, agent_name: str, tags: list):
        return self._tag_ops.set_agent_tags(agent_name, tags)

    def add_agent_tag(self, agent_name: str, tag: str):
        return self._tag_ops.add_tag(agent_name, tag)

    def remove_agent_tag(self, agent_name: str, tag: str):
        return self._tag_ops.remove_tag(agent_name, tag)

    def list_all_tags(self):
        return self._tag_ops.list_all_tags()

    def get_agents_by_tag(self, tag: str):
        return self._tag_ops.get_agents_by_tag(tag)

    def get_agents_by_tags(self, tags: list):
        return self._tag_ops.get_agents_by_tags(tags)

    def delete_agent_tags(self, agent_name: str):
        return self._tag_ops.delete_agent_tags(agent_name)

    def get_tags_for_agents(self, agent_names: list):
        return self._tag_ops.get_tags_for_agents(agent_names)

    # =========================================================================
    # System Views (delegated to db/system_views.py) - ORG-001 Phase 2
    # =========================================================================

    def create_system_view(self, owner_id: str, data):
        return self._system_view_ops.create_view(owner_id, data)

    def get_system_view(self, view_id: str):
        return self._system_view_ops.get_view(view_id)

    def list_user_system_views(self, user_id: str):
        return self._system_view_ops.list_user_views(user_id)

    def list_all_system_views(self):
        return self._system_view_ops.list_all_views()

    def update_system_view(self, view_id: str, data):
        return self._system_view_ops.update_view(view_id, data)

    def delete_system_view(self, view_id: str):
        return self._system_view_ops.delete_view(view_id)

    def can_user_view_system_view(self, user_id: str, view_id: str):
        return self._system_view_ops.can_user_view(user_id, view_id)

    def can_user_edit_system_view(self, user_id: str, view_id: str, is_admin: bool = False):
        return self._system_view_ops.can_user_edit_view(user_id, view_id, is_admin)

    # =========================================================================
    # Agent Notifications (delegated to db/notifications.py) - NOTIF-001
    # =========================================================================

    def create_notification(self, agent_name: str, data):
        return self._notification_ops.create_notification(agent_name, data)

    def get_notification(self, notification_id: str):
        return self._notification_ops.get_notification(notification_id)

    def list_notifications(self, agent_name=None, status=None, priority=None, category=None, limit=100):
        return self._notification_ops.list_notifications(agent_name, status, priority, category, limit)

    def list_agent_notifications(self, agent_name: str, status=None, limit=50):
        return self._notification_ops.list_agent_notifications(agent_name, status, limit)

    def acknowledge_notification(self, notification_id: str, acknowledged_by: str):
        return self._notification_ops.acknowledge_notification(notification_id, acknowledged_by)

    def dismiss_notification(self, notification_id: str, dismissed_by: str):
        return self._notification_ops.dismiss_notification(notification_id, dismissed_by)

    def dismiss_all_notifications(self, dismissed_by: str, agent_name=None,
                                  accessible_agent_names=None):
        return self._notification_ops.dismiss_all(
            dismissed_by, agent_name, accessible_agent_names
        )

    def delete_agent_notifications(self, agent_name: str):
        return self._notification_ops.delete_agent_notifications(agent_name)

    def count_pending_notifications(self, agent_name=None, agent_names=None):
        return self._notification_ops.count_pending_notifications(agent_name, agent_names)

    # =========================================================================
    # Subscription Credentials (delegated to db/subscriptions.py) - SUB-002
    # =========================================================================

    def create_subscription(self, name: str, token: str, owner_id: int,
                            subscription_type: str = None, rate_limit_tier: str = None):
        return self._subscription_ops.create_subscription(
            name, token, owner_id, subscription_type, rate_limit_tier
        )

    def get_subscription(self, subscription_id: str):
        return self._subscription_ops.get_subscription(subscription_id)

    def get_subscription_by_name(self, name: str):
        return self._subscription_ops.get_subscription_by_name(name)

    def get_subscription_token(self, subscription_id: str):
        return self._subscription_ops.get_subscription_token(subscription_id)

    def list_subscriptions(self, owner_id: int = None):
        return self._subscription_ops.list_subscriptions(owner_id)

    def has_any_subscription(self):
        return self._subscription_ops.has_any_subscription()

    def list_agents_awaiting_first_credential(self):
        """ent#582: agents the install's first Claude credential should reach."""
        return self._subscription_ops.list_agents_awaiting_first_credential()

    def list_subscriptions_with_agents(self, owner_id: int = None):
        return self._subscription_ops.list_subscriptions_with_agents(owner_id)

    def delete_subscription(self, subscription_id: str):
        return self._subscription_ops.delete_subscription(subscription_id)

    def assign_subscription_to_agent(self, agent_name: str, subscription_id: str, **kwargs):
        return self._subscription_ops.assign_subscription_to_agent(agent_name, subscription_id, **kwargs)

    def clear_agent_subscription(self, agent_name: str):
        return self._subscription_ops.clear_agent_subscription(agent_name)

    def get_agent_subscription(self, agent_name: str):
        return self._subscription_ops.get_agent_subscription(agent_name)

    def get_agents_by_subscription(self, subscription_id: str):
        return self._subscription_ops.get_agents_by_subscription(subscription_id)

    def get_agent_subscription_id(self, agent_name: str):
        return self._subscription_ops.get_agent_subscription_id(agent_name)

    def list_assignable_subscriptions(self):
        """#2409: the new-agent auto-assign candidate list — filter only,
        load-balance order; ranking lives in `services.subscription_service`."""
        return self._subscription_ops.list_assignable_subscriptions()

    # --- SUB-003: Rate-Limit Tracking ---

    def record_rate_limit_event(self, agent_name: str, subscription_id: str, error_message: str = "", failure_kind: str = "rate_limit"):
        return self._subscription_ops.record_rate_limit_event(agent_name, subscription_id, error_message, failure_kind)

    def is_subscription_rate_limited(self, subscription_id: str):
        """Throttled (429) in the last 2h — the DISPLAY predicate (#2352)."""
        return self._subscription_ops.is_subscription_rate_limited(subscription_id)

    def rate_limited_subscription_ids(self, subscription_ids):
        """The batched form of `is_subscription_rate_limited` — one query for a
        whole sweep or dashboard poll (#2443)."""
        return self._subscription_ops.rate_limited_subscription_ids(subscription_ids)

    def has_recent_subscription_failures(self, subscription_id: str, hours: int = 2):
        """Failed for ANY reason in the window — the CANDIDATE-SKIP predicate
        used by auto-switch and assignment (#2352). Not interchangeable with
        `is_subscription_rate_limited`."""
        return self._subscription_ops.has_recent_subscription_failures(
            subscription_id, hours
        )

    def clear_rate_limit_events(self, agent_name: str, subscription_id: str):
        return self._subscription_ops.clear_rate_limit_events(agent_name, subscription_id)

    def cleanup_old_rate_limit_events(self, retention_days: int = 30, chunk_size: int = 1000):
        return self._subscription_ops.cleanup_old_rate_limit_events(
            retention_days, chunk_size
        )

    # ent#433 — subscription headroom history + failure-event retention.
    # These delegations are hand-written because DatabaseManager has NO
    # __getattr__ fallback; a missing one raises AttributeError on the first
    # real request while every suite that mocks the `database` module stays
    # green (docs/memory/learnings.md, 2026-07-06).
    def insert_headroom_history(self, subscription_id: str, snapshot: dict):
        return self._subscription_ops.insert_headroom_history(subscription_id, snapshot)

    def get_headroom_history(self, subscription_id: str, *, hours: int, bucket: str):
        return self._subscription_ops.get_headroom_history(
            subscription_id, hours=hours, bucket=bucket
        )

    def count_headroom_history_candidates(self, retention_days: int, limit: int):
        return self._subscription_ops.count_headroom_history_candidates(
            retention_days, limit
        )

    def prune_headroom_history(self, retention_days: int = 30, chunk_size: int = 1000):
        return self._subscription_ops.prune_headroom_history(retention_days, chunk_size)

    def count_rate_limit_event_candidates(self, retention_days: int, limit: int):
        return self._subscription_ops.count_rate_limit_event_candidates(
            retention_days, limit
        )

    def list_viable_alternative_subscriptions(self, current_subscription_id: str):
        """#2409: the auto-switch candidate list — filter only, load-balance
        order; ranking lives in `services.subscription_auto_switch`."""
        return self._subscription_ops.list_viable_alternative_subscriptions(current_subscription_id)

    def list_recently_failed_alternatives(self, current_subscription_id: str):
        """#2638: the COMPLEMENT of the candidate list — the alternatives the 2h
        skip-list is excluding, which the switcher may readmit only on positive
        fresh evidence."""
        return self._subscription_ops.list_recently_failed_alternatives(current_subscription_id)

    def last_failure_at_by_subscription(self, subscription_ids, hours: int = 2):
        """#2638: newest failure instant per subscription inside the window, one
        query — the instant a provider reset time is compared against."""
        return self._subscription_ops.last_failure_at_by_subscription(
            subscription_ids, hours=hours
        )

    def get_subscription_usage(self, subscription_id: str):
        """Return rolling usage totals for a subscription (SUB-004)."""
        return self._subscription_ops.get_subscription_usage(subscription_id)

    # --- #471: Usage observability ---

    def get_failure_event_counts(self, subscription_id: str, hours: int = 24):
        return self._subscription_ops.get_failure_event_counts(subscription_id, hours)

    def get_failure_event_counts_by_subscription(self, hours: int = 24):
        return self._subscription_ops.get_failure_event_counts_by_subscription(hours)

    def get_agent_subscription_map(self, agent_names=None):
        return self._subscription_ops.get_agent_subscription_map(agent_names)

    def get_subscription_usage_breakdown(self, subscription_id: str):
        return self._subscription_ops.get_subscription_usage_breakdown(subscription_id)

    # =========================================================================
    # Agent Monitoring (delegated to db/monitoring.py) - MON-001
    # =========================================================================

    def create_health_check(self, agent_name: str, check_type: str, status: str,
                            docker_metrics: dict = None, network_metrics: dict = None,
                            business_metrics: dict = None, error_message: str = None):
        return self._monitoring_ops.create_health_check(
            agent_name, check_type, status, docker_metrics,
            network_metrics, business_metrics, error_message
        )

    def get_latest_health_check(self, agent_name: str, check_type: str = "aggregate"):
        return self._monitoring_ops.get_latest_health_check(agent_name, check_type)

    def get_agent_health_history(self, agent_name: str, check_type: str = "aggregate",
                                  hours: int = 24, limit: int = 100):
        return self._monitoring_ops.get_agent_health_history(agent_name, check_type, hours, limit)

    def get_agent_health_history_page(self, agent_name: str, check_type: str, hours: int, limit: int):
        return self._monitoring_ops.get_agent_health_history_page(agent_name, check_type, hours, limit)

    def get_agent_reachability_buckets(self, agent_name: str, hours: int, *, now=None):
        return self._monitoring_ops.get_agent_reachability_buckets(agent_name, hours, now=now)

    def get_all_latest_health_checks(self, agent_names: list = None, check_type: str = "aggregate"):
        return self._monitoring_ops.get_all_latest_health_checks(agent_names, check_type)

    def get_health_summary(self, agent_names: list = None):
        return self._monitoring_ops.get_health_summary(agent_names)

    def get_health_window_figures(self, agent_name: str, hours: int = 24):
        return self._monitoring_ops.get_health_window_figures(agent_name, hours)

    def cleanup_old_health_records(self, days: int = 7, chunk_size: int = 1000):
        return self._monitoring_ops.cleanup_old_records(days, chunk_size)

    def get_alert_cooldown(self, agent_name: str, condition: str):
        return self._monitoring_ops.get_cooldown(agent_name, condition)

    def set_alert_cooldown(self, agent_name: str, condition: str):
        return self._monitoring_ops.set_cooldown(agent_name, condition)

    def clear_alert_cooldown(self, agent_name: str, condition: str):
        return self._monitoring_ops.clear_cooldown(agent_name, condition)

    def is_in_alert_cooldown(self, agent_name: str, condition: str, cooldown_seconds: int):
        return self._monitoring_ops.is_in_cooldown(agent_name, condition, cooldown_seconds)

    def cleanup_alert_cooldowns(self, agent_name: str = None):
        return self._monitoring_ops.cleanup_cooldowns(agent_name)

    # =========================================================================
    # Dashboard History (delegated to db/dashboard_history.py) - DASH-001
    # =========================================================================

    def capture_dashboard_snapshot(self, agent_name: str, config: dict, dashboard_mtime: str):
        return self._dashboard_history_ops.capture_dashboard_snapshot(agent_name, config, dashboard_mtime)

    def get_widget_history(self, agent_name: str, widget_key: str, hours: int = 24, limit: int = 100):
        return self._dashboard_history_ops.get_widget_history(agent_name, widget_key, hours, limit)

    def get_all_widget_history(self, agent_name: str, hours: int = 24):
        return self._dashboard_history_ops.get_all_widget_history(agent_name, hours)

    def calculate_widget_stats(self, values: list):
        return self._dashboard_history_ops.calculate_widget_stats(values)

    def get_last_captured_mtime(self, agent_name: str):
        return self._dashboard_history_ops.get_last_captured_mtime(agent_name)

    def cleanup_old_dashboard_snapshots(self, days: int = 30):
        return self._dashboard_history_ops.cleanup_old_snapshots(days)

    def delete_agent_dashboard_history(self, agent_name: str):
        return self._dashboard_history_ops.delete_agent_dashboard_history(agent_name)

    def cache_valid_dashboard(self, agent_name: str, config: dict, last_modified: str = None):
        return self._dashboard_history_ops.cache_valid_dashboard(agent_name, config, last_modified)

    def get_cached_dashboard(self, agent_name: str):
        return self._dashboard_history_ops.get_cached_dashboard(agent_name)

    def delete_cached_dashboard(self, agent_name: str):
        return self._dashboard_history_ops.delete_cached_dashboard(agent_name)

    def has_cached_dashboard(self, agent_name: str) -> bool:
        return self._dashboard_history_ops.has_cached_dashboard(agent_name)

    def get_agent_execution_stats(self, agent_name: str, hours: int = 24):
        return self._schedule_ops.get_agent_execution_stats(agent_name, hours)

    def get_agent_last_execution_at(self, agent_name: str):
        """#1854: all-time MAX(started_at) for the agent (MCP-key `stale` health)."""
        return self._schedule_ops.get_agent_last_execution_at(agent_name)

    def agent_has_running_execution(self, agent_name: str):
        """ent#582: would a restart kill a turn right now?"""
        return self._schedule_ops.agent_has_running_execution(agent_name)

    def get_schedule_analytics(self, schedule_id: str, hours: int,
                                agent_name: str):
        return self._schedule_ops.get_schedule_analytics(
            schedule_id, hours, agent_name,
        )

    def get_agent_analytics(self, agent_name: str, hours: int, *,
                            scope_to_viewer=False, viewer_email=None):
        # #3139: `scope_to_viewer` narrows to what a Workspace client can account for.
        return self._schedule_ops.get_agent_analytics(
            agent_name, hours, scope_to_viewer=scope_to_viewer, viewer_email=viewer_email)

    def get_agent_schedules_summary(self, agent_name: str, hours: int):
        return self._schedule_ops.get_agent_schedules_summary(agent_name, hours)

    def get_agent_token_stats(self, agent_name: str):
        return self._schedule_ops.get_agent_token_stats(agent_name)

    # =========================================================================
    # Slack Integration (delegated to db/slack.py) - SLACK-001
    # =========================================================================

    def create_slack_connection(self, link_id: str, slack_team_id: str, slack_team_name: str,
                                 slack_bot_token: str, connected_by: str):
        return self._slack_ops.create_slack_connection(
            link_id, slack_team_id, slack_team_name, slack_bot_token, connected_by
        )

    def get_slack_connection(self, connection_id: str):
        return self._slack_ops.get_slack_connection(connection_id)

    def get_slack_connection_by_link(self, link_id: str):
        return self._slack_ops.get_slack_connection_by_link(link_id)

    def get_slack_connection_by_team(self, slack_team_id: str):
        return self._slack_ops.get_slack_connection_by_team(slack_team_id)

    def update_slack_connection(self, connection_id: str, enabled: bool = None, slack_team_name: str = None):
        return self._slack_ops.update_slack_connection(connection_id, enabled, slack_team_name)

    def delete_slack_connection(self, connection_id: str):
        return self._slack_ops.delete_slack_connection(connection_id)

    def delete_slack_connection_by_link(self, link_id: str):
        return self._slack_ops.delete_slack_connection_by_link(link_id)

    def get_slack_user_verification(self, link_id: str, slack_user_id: str, slack_team_id: str):
        return self._slack_ops.get_user_verification(link_id, slack_user_id, slack_team_id)

    def create_slack_user_verification(self, link_id: str, slack_user_id: str, slack_team_id: str,
                                        verified_email: str, verification_method: str):
        return self._slack_ops.create_user_verification(
            link_id, slack_user_id, slack_team_id, verified_email, verification_method
        )

    def get_slack_pending_verification(self, slack_user_id: str, slack_team_id: str):
        return self._slack_ops.get_pending_verification(slack_user_id, slack_team_id)

    def create_slack_pending_verification(self, link_id: str, slack_user_id: str, slack_team_id: str,
                                           email: str = None, code: str = None, state: str = "awaiting_email"):
        return self._slack_ops.create_pending_verification(
            link_id, slack_user_id, slack_team_id, email, code, state
        )

    def update_slack_pending_verification(self, slack_user_id: str, slack_team_id: str,
                                           email: str = None, code: str = None, state: str = None):
        return self._slack_ops.update_pending_verification(slack_user_id, slack_team_id, email, code, state)

    def delete_slack_pending_verification(self, slack_user_id: str, slack_team_id: str):
        return self._slack_ops.delete_pending_verification(slack_user_id, slack_team_id)

    def get_slack_sign_in(self, team_id: str, slack_user_id: str):
        return self._slack_ops.get_sign_in(team_id, slack_user_id)

    def set_slack_sign_in(self, team_id: str, slack_user_id: str, verified_email: str):
        return self._slack_ops.set_sign_in(team_id, slack_user_id, verified_email)

    def delete_slack_sign_in(self, team_id: str, slack_user_id: str):
        return self._slack_ops.delete_sign_in(team_id, slack_user_id)

    def cleanup_expired_slack_pending_verifications(self):
        return self._slack_ops.cleanup_expired_pending_verifications()

    # =========================================================================
    # Slack Multi-Agent Channels (delegated to db/slack_channels.py)
    # =========================================================================

    def create_slack_workspace(self, team_id, team_name, bot_token, connected_by=None):
        return self._slack_channel_ops.create_workspace(team_id, team_name, bot_token, connected_by)

    def get_slack_workspace(self, team_id):
        return self._slack_channel_ops.get_workspace_by_team(team_id)

    def get_slack_workspace_bot_token(self, team_id):
        return self._slack_channel_ops.get_workspace_bot_token(team_id)

    def get_slack_bot_token_for_channel(self, slack_channel_id):
        return self._slack_channel_ops.get_bot_token_for_channel(slack_channel_id)

    def get_all_slack_workspaces(self):
        return self._slack_channel_ops.get_all_workspaces()

    def delete_slack_workspace(self, team_id):
        return self._slack_channel_ops.delete_workspace(team_id)

    def bind_slack_channel_to_agent(self, team_id, slack_channel_id, slack_channel_name,
                                     agent_name, created_by=None, is_dm_default=False):
        return self._slack_channel_ops.bind_channel_to_agent(
            team_id, slack_channel_id, slack_channel_name, agent_name, created_by, is_dm_default
        )

    def get_slack_channel_agent(self, team_id, slack_channel_id):
        return self._slack_channel_ops.get_channel_agent(team_id, slack_channel_id)

    def get_slack_agent_name_for_channel(self, team_id, slack_channel_id):
        return self._slack_channel_ops.get_agent_name_for_channel(team_id, slack_channel_id)

    def get_slack_dm_default_agent(self, team_id):
        return self._slack_channel_ops.get_dm_default_agent(team_id)

    def set_slack_dm_default(self, team_id, agent_name):
        return self._slack_channel_ops.set_dm_default(team_id, agent_name)

    def get_slack_agents_for_workspace(self, team_id):
        return self._slack_channel_ops.get_agents_for_workspace(team_id)

    def get_slack_channel_for_agent(self, team_id, agent_name):
        return self._slack_channel_ops.get_channel_for_agent(team_id, agent_name)

    def get_slack_channels_for_agent(self, agent_name):
        return self._slack_channel_ops.get_channels_for_agent(agent_name)

    def set_slack_channel_allow_proactive(self, team_id, slack_channel_id, enabled):
        """ent#223 — toggle per-channel proactive consent on a channel binding."""
        return self._slack_channel_ops.set_channel_allow_proactive(
            team_id, slack_channel_id, enabled)

    def unbind_slack_agent(self, team_id, agent_name):
        return self._slack_channel_ops.unbind_agent(team_id, agent_name)

    def register_slack_active_thread(self, team_id, channel_id, thread_ts, agent_name):
        return self._slack_channel_ops.register_active_thread(team_id, channel_id, thread_ts, agent_name)

    def is_slack_active_thread(self, team_id, channel_id, thread_ts):
        return self._slack_channel_ops.is_active_thread(team_id, channel_id, thread_ts)

    # =========================================================================
    # Telegram Bot Integration (delegated to db/telegram_channels.py) - TELEGRAM-001
    # =========================================================================

    def create_telegram_binding(self, agent_name, bot_token, bot_username=None, bot_id=None):
        return self._telegram_channel_ops.create_binding(agent_name, bot_token, bot_username, bot_id)

    def get_telegram_binding(self, agent_name):
        return self._telegram_channel_ops.get_binding_by_agent(agent_name)

    def get_telegram_binding_by_bot_id(self, bot_id):
        return self._telegram_channel_ops.get_binding_by_bot_id(bot_id)

    def get_telegram_binding_by_webhook_secret(self, webhook_secret):
        return self._telegram_channel_ops.get_binding_by_webhook_secret(webhook_secret)

    def get_telegram_bot_token(self, agent_name):
        return self._telegram_channel_ops.get_decrypted_bot_token(agent_name)

    def decrypt_telegram_bot_token(self, encrypted):
        # ent#264: decrypt from a binding row already in hand (single binding
        # read per turn in the adapter's indicate_processing).
        return self._telegram_channel_ops.decrypt_bot_token(encrypted)

    def set_telegram_progress_indicator(self, agent_name, enabled):
        # ent#264: per-binding in-progress indicator toggle (default ON).
        return self._telegram_channel_ops.set_progress_indicator_enabled(agent_name, enabled)

    def set_telegram_can_read_all_group_messages(self, agent_name, value):
        # ent#600: Telegram's getMe.can_read_all_group_messages (None = not reported).
        return self._telegram_channel_ops.set_can_read_all_group_messages(agent_name, value)

    def touch_telegram_group_untagged_seen(self, binding_id, chat_id):
        # ent#600: an un-tagged message reached the bot in this group.
        return self._telegram_channel_ops.touch_group_untagged_seen(binding_id, chat_id)

    def get_all_telegram_bindings(self):
        return self._telegram_channel_ops.get_all_bindings()

    def update_telegram_webhook_url(self, agent_name, webhook_url):
        return self._telegram_channel_ops.update_webhook_url(agent_name, webhook_url)

    def update_telegram_last_update_id(self, agent_name, update_id):
        return self._telegram_channel_ops.update_last_update_id(agent_name, update_id)

    def delete_telegram_binding(self, agent_name):
        return self._telegram_channel_ops.delete_binding(agent_name)

    def record_telegram_inbound(self, binding_id, telegram_user_id, telegram_username=None):
        return self._telegram_channel_ops.record_inbound(binding_id, telegram_user_id, telegram_username)

    def list_telegram_verified_links_for_user(self, telegram_user_id):
        return self._telegram_channel_ops.list_verified_links_for_user(telegram_user_id)

    def list_telegram_clients_for_agent(self, agent_name):
        return self._telegram_channel_ops.list_clients_for_agent(agent_name)

    def get_telegram_verified_email(self, binding_id, telegram_user_id):
        return self._telegram_channel_ops.get_verified_email(binding_id, telegram_user_id)

    def set_telegram_verified_email(self, binding_id, telegram_user_id, email):
        return self._telegram_channel_ops.set_verified_email(binding_id, telegram_user_id, email)

    def clear_telegram_verified_email(self, binding_id, telegram_user_id):
        return self._telegram_channel_ops.clear_verified_email(binding_id, telegram_user_id)

    def get_telegram_chat_link(self, binding_id, telegram_user_id):
        # ent#265: DM destination check for the completion reporter (a chat link
        # proves the user cold-started this bot — consent-by-construction).
        return self._telegram_channel_ops.get_chat_link(binding_id, telegram_user_id)

    def get_telegram_chat_link_by_verified_email(self, binding_id, email):
        """Reverse lookup: find chat link by verified email for proactive messaging (#321)."""
        return self._telegram_channel_ops.get_chat_link_by_verified_email(binding_id, email)

    # Telegram Group Configs (TGRAM-GROUP)

    def get_or_create_telegram_group_config(self, binding_id, chat_id, chat_title=None, chat_type="group"):
        return self._telegram_channel_ops.get_or_create_group_config(binding_id, chat_id, chat_title, chat_type)

    def get_telegram_group_config(self, binding_id, chat_id):
        return self._telegram_channel_ops.get_group_config(binding_id, chat_id)

    def get_telegram_groups_for_agent(self, agent_name):
        return self._telegram_channel_ops.get_groups_for_agent(agent_name)

    def update_telegram_group_config(
        self, group_config_id, trigger_mode=None, welcome_enabled=None,
        welcome_text=None, allow_proactive=None, context_enabled=None,
    ):
        # Keyword passthrough (ent#265 / eng M3): a positional append here risks a
        # silent allow_proactive→welcome_text swap if the ops signature ever moves.
        return self._telegram_channel_ops.update_group_config(
            group_config_id,
            trigger_mode=trigger_mode,
            welcome_enabled=welcome_enabled,
            welcome_text=welcome_text,
            allow_proactive=allow_proactive,
            context_enabled=context_enabled,   # ent#600: group-context opt-out
        )

    def deactivate_telegram_group_config(self, binding_id, chat_id):
        return self._telegram_channel_ops.deactivate_group_config(binding_id, chat_id)

    # Telegram Group Verification (group_auth_mode support)

    def is_telegram_group_verified(self, binding_id, chat_id):
        return self._telegram_channel_ops.is_group_verified(binding_id, chat_id)

    def get_telegram_group_verified_email(self, binding_id, chat_id):
        return self._telegram_channel_ops.get_group_verified_email(binding_id, chat_id)

    def set_telegram_group_verified(self, binding_id, chat_id, email):
        return self._telegram_channel_ops.set_group_verified(binding_id, chat_id, email)

    def clear_telegram_group_verification(self, binding_id, chat_id):
        return self._telegram_channel_ops.clear_group_verification(binding_id, chat_id)

    # =========================================================================
    # WhatsApp (Twilio) Integration (delegated to db/whatsapp_channels.py) - WHATSAPP-001
    # =========================================================================

    def create_whatsapp_binding(self, agent_name, account_sid, auth_token, from_number,
                                messaging_service_sid=None, display_name=None, created_by=None):
        return self._whatsapp_channel_ops.create_binding(
            agent_name, account_sid, auth_token, from_number,
            messaging_service_sid, display_name, created_by,
        )

    def get_whatsapp_binding(self, agent_name):
        return self._whatsapp_channel_ops.get_binding_by_agent(agent_name)

    def get_whatsapp_binding_by_webhook_secret(self, webhook_secret):
        return self._whatsapp_channel_ops.get_binding_by_webhook_secret(webhook_secret)

    def get_whatsapp_auth_token(self, agent_name):
        return self._whatsapp_channel_ops.get_decrypted_auth_token(agent_name)

    def get_all_whatsapp_bindings(self):
        return self._whatsapp_channel_ops.get_all_bindings()

    def update_whatsapp_webhook_url(self, agent_name, webhook_url):
        return self._whatsapp_channel_ops.update_webhook_url(agent_name, webhook_url)

    def delete_whatsapp_binding(self, agent_name):
        return self._whatsapp_channel_ops.delete_binding(agent_name)

    def record_whatsapp_inbound(self, binding_id, wa_user_phone, wa_user_name=None):
        return self._whatsapp_channel_ops.record_inbound(
            binding_id, wa_user_phone, wa_user_name
        )

    def get_whatsapp_verified_email(self, binding_id, wa_user_phone):
        return self._whatsapp_channel_ops.get_verified_email(binding_id, wa_user_phone)

    def get_whatsapp_verified_link(self, binding_id, wa_user_phone):
        return self._whatsapp_channel_ops.get_verified_link(binding_id, wa_user_phone)

    def set_whatsapp_verified_email(self, binding_id, wa_user_phone, email):
        return self._whatsapp_channel_ops.set_verified_email(binding_id, wa_user_phone, email)

    def clear_whatsapp_verified_email(self, binding_id, wa_user_phone):
        return self._whatsapp_channel_ops.clear_verified_email(binding_id, wa_user_phone)

    def get_whatsapp_chat_link_by_verified_email(self, binding_id, email):
        return self._whatsapp_channel_ops.get_chat_link_by_verified_email(binding_id, email)

    def list_whatsapp_verified_links_for_user(self, wa_user_phone):
        return self._whatsapp_channel_ops.list_verified_links_for_user(wa_user_phone)

    def list_whatsapp_clients_for_agent(self, agent_name):
        return self._whatsapp_channel_ops.list_clients_for_agent(agent_name)

    # =========================================================================
    # VoIP Telephony (delegated to db/voip.py) - VOIP-001 (#1056)
    # =========================================================================

    def create_voip_binding(self, agent_name, account_sid, auth_token, from_number,
                            daily_call_cap=None, display_name=None,
                            inbound_number=None, created_by=None):
        return self._voip_ops.create_binding(
            agent_name, account_sid, auth_token, from_number,
            daily_call_cap=daily_call_cap, display_name=display_name,
            inbound_number=inbound_number, created_by=created_by,
        )

    def get_voip_binding(self, agent_name):
        return self._voip_ops.get_binding_by_agent(agent_name)

    def get_voip_binding_by_webhook_secret(self, webhook_secret):
        return self._voip_ops.get_binding_by_webhook_secret(webhook_secret)

    def get_voip_auth_token(self, agent_name):
        return self._voip_ops.get_decrypted_auth_token(agent_name)

    def get_all_voip_bindings(self):
        return self._voip_ops.get_all_bindings()

    def update_voip_webhook_url(self, agent_name, webhook_url):
        return self._voip_ops.update_webhook_url(agent_name, webhook_url)

    def delete_voip_binding(self, agent_name):
        return self._voip_ops.delete_binding(agent_name)

    def set_voip_enabled(self, agent_name, enabled):
        return self._voip_ops.set_enabled(agent_name, enabled)

    def create_voip_call_log(self, call_id, agent_name, to_number, chat_session_id=None,
                            initiated_by_user_id=None, initiated_by_email=None,
                            direction="outbound"):
        return self._voip_ops.create_call_log(
            call_id, agent_name, to_number, chat_session_id=chat_session_id,
            initiated_by_user_id=initiated_by_user_id,
            initiated_by_email=initiated_by_email, direction=direction,
        )

    def update_voip_call_status(self, call_id, status, twilio_call_sid=None,
                               error=None, duration_ms=None):
        return self._voip_ops.update_call_status(
            call_id, status, twilio_call_sid=twilio_call_sid,
            error=error, duration_ms=duration_ms,
        )

    def count_voip_calls_since(self, agent_name, hours=24):
        return self._voip_ops.count_calls_since(agent_name, hours=hours)

    # =========================================================================
    # Nevermined card delegation (delegated to db/nevermined_delegation.py) - ent#966
    # =========================================================================

    def get_nevermined_organization(self):
        return self._nevermined_delegation_ops.get_organization()

    def get_nevermined_organization_secrets(self):
        return self._nevermined_delegation_ops.get_organization_secrets()

    def save_nevermined_organization(self, org_id, environment, secrets, updated_by):
        return self._nevermined_delegation_ops.save_organization(
            org_id, environment, secrets, updated_by
        )

    def delete_nevermined_organization(self):
        return self._nevermined_delegation_ops.delete_organization()

    def count_active_agent_delegations(self):
        return self._nevermined_delegation_ops.count_active_delegations()

    def get_active_agent_delegation(self, agent_name):
        return self._nevermined_delegation_ops.get_active_delegation(agent_name)

    def list_agent_delegation_history(self, agent_name, limit=10):
        return self._nevermined_delegation_ops.list_delegation_history(agent_name, limit)

    def agent_delegation_bound_elsewhere(self, delegation_id, agent_name):
        return self._nevermined_delegation_ops.delegation_bound_elsewhere(delegation_id, agent_name)

    def insert_agent_delegation(self, agent_name, delegation_id, payment_method_id, provider,
                                environment, api_key_injected, created_by):
        return self._nevermined_delegation_ops.insert_delegation(
            agent_name, delegation_id, payment_method_id, provider,
            environment, api_key_injected, created_by,
        )

    def delete_agent_delegation_row(self, row_id):
        return self._nevermined_delegation_ops.delete_delegation_row(row_id)

    def revoke_agent_delegation(self, row_id, revoked_by):
        return self._nevermined_delegation_ops.revoke_delegation(row_id, revoked_by)

    # =========================================================================
    # Nevermined Payment Integration (delegated to db/nevermined.py) - NVM-001
    # =========================================================================

    def create_or_update_nevermined_config(self, agent_name, nvm_api_key, nvm_environment,
                                            nvm_agent_id, nvm_plan_id, credits_per_request=1):
        return self._nevermined_ops.create_or_update_config(
            agent_name, nvm_api_key, nvm_environment, nvm_agent_id, nvm_plan_id, credits_per_request
        )

    def get_nevermined_config(self, agent_name):
        return self._nevermined_ops.get_config(agent_name)

    def get_nevermined_config_with_key(self, agent_name):
        return self._nevermined_ops.get_config_with_key(agent_name)

    def delete_nevermined_config(self, agent_name):
        return self._nevermined_ops.delete_config(agent_name)

    def set_nevermined_enabled(self, agent_name, enabled):
        return self._nevermined_ops.set_enabled(agent_name, enabled)

    def is_nevermined_enabled(self, agent_name):
        return self._nevermined_ops.is_nevermined_enabled(agent_name)

    def log_nevermined_payment(self, agent_name, action, success, **kwargs):
        return self._nevermined_ops.log_payment(agent_name, action, success, **kwargs)

    def get_nevermined_payment_log(self, agent_name, limit=50):
        return self._nevermined_ops.get_payment_log(agent_name, limit)

    def nevermined_payer_owns_execution(self, agent_name, execution_id, subscriber_address):
        return self._nevermined_ops.payer_owns_execution(
            agent_name, execution_id, subscriber_address
        )

    def get_nevermined_settlement_failures(self, limit=50):
        return self._nevermined_ops.get_settlement_failures(limit)

    def get_nevermined_payment_log_entry(self, log_id):
        return self._nevermined_ops.get_payment_log_entry(log_id)

    # =========================================================================
    # Person tags on the queue-item ledger (db/queue_mentions.py) - ent#631
    # =========================================================================

    def create_person_mention(self, **kwargs):
        return self._queue_mention_ops.create(**kwargs)

    def list_person_mentions_for(self, email, limit=200):
        return self._queue_mention_ops.list_for_addressee(email, limit)

    def get_person_mention(self, item_id):
        return self._queue_mention_ops.get(item_id)

    def mark_person_mention_read(self, item_id, email, now):
        return self._queue_mention_ops.mark_read(item_id, email, now)

    def list_person_mentions_by_prefix(self, prefix, limit=2000, agent_names=None):
        return self._queue_mention_ops.list_by_request_prefix(prefix, limit, agent_names)

    # =========================================================================
    # Operator Queue (delegated to db/operator_queue.py) - OPS-001
    # =========================================================================

    def create_operator_queue_item(self, agent_name, item, *, channel=None, raised_by=None):
        # trinity-enterprise#611: provenance is keyword-only — never from `item`.
        return self._operator_queue_ops.create_item(
            agent_name, item, channel=channel, raised_by=raised_by,
        )

    def create_operator_queue_item_with_outcome(self, agent_name, item, *, channel=None, raised_by=None):
        # trinity-enterprise#611: the file poller's create — `(id, inserted)`, so a
        # repeat is never counted as an admission.
        return self._operator_queue_ops.create_item_with_outcome(
            agent_name, item, channel=channel, raised_by=raised_by,
        )

    def create_native_operator_queue_item(self, agent_name, item, *, max_pending, channel,
                                          raised_by, to_role, resolved_to, proposal,
                                          supersedes_expired, exclude_request_id_prefixes=None,
                                          replaces=None, guard_pending_proposal=False,
                                          carry_raise_history=False, ended_for=None):
        # trinity-enterprise#611: an agent-raised ask — replay, depth cap and insert
        # in one per-agent serialized step. #3130: the prefixes leave platform
        # rows out of the depth cap. #3247: `replaces` ends one of the agent's
        # own pending asks in the same transaction.
        return self._operator_queue_ops.create_native_item(
            agent_name, item, max_pending=max_pending, channel=channel,
            raised_by=raised_by, to_role=to_role, resolved_to=resolved_to,
            proposal=proposal, supersedes_expired=supersedes_expired,
            exclude_request_id_prefixes=exclude_request_id_prefixes,
            replaces=replaces,
            guard_pending_proposal=guard_pending_proposal,
            # abilityai/trinity-enterprise#1367: an alert replacing the agent's
            # own pending alert carries the first raise's date and a count.
            carry_raise_history=carry_raise_history,
            ended_for=ended_for,  # abilityai/trinity-enterprise#1632
        )

    def prune_operator_queue_terminal_items(self, retention_days, responded_retention_days, limit=5000):
        # #1142: retention sweep for terminal operator-queue rows.
        return self._operator_queue_ops.prune_terminal_items(
            retention_days, responded_retention_days, limit
        )

    def get_operator_queue_item(self, item_id):
        return self._operator_queue_ops.get_item(item_id)

    def get_operator_queue_items_by_ids(self, item_ids):
        # #4671: the batch form of `get_operator_queue_item`.
        return self._operator_queue_ops.get_items(item_ids)

    def get_operator_queue_item_for_agent_by_request_id(self, agent_name, request_id):
        # trinity-enterprise#611: the agent's own readback — ignores Clear All.
        return self._operator_queue_ops.get_item_for_agent_by_request_id(agent_name, request_id)

    def list_expired_operator_queue_proposals(self, agent_name, limit, raised_by=None):
        # trinity-enterprise#611: the native create's re-ask guard (C6).
        return self._operator_queue_ops.list_expired_proposals_for_agent(agent_name, limit, raised_by)

    def list_pending_operator_queue_proposals(self, agent_name, limit, raised_by=None):
        # #3247 T8: the native create's pending-proposal guard (`already_pending`).
        return self._operator_queue_ops.list_pending_proposals_for_agent(agent_name, limit, raised_by)

    def list_pending_operator_queue_asks(self, agent_name, limit, exclude_request_id_prefixes=None):
        # #3247: the agent's own pending asks for the Execution Context line.
        return self._operator_queue_ops.list_pending_asks_for_agent(
            agent_name, limit, exclude_request_id_prefixes)

    def list_pending_ask_ids_for_execution(self, execution_id: str, limit: int = 10):
        """ent#1102: the asks one execution parked and never got answered."""
        return self._operator_queue_ops.list_pending_ask_ids_for_execution(
            execution_id, limit
        )

    def list_recent_operator_queue_endings(self, agent_name, since, limit,
                                           exclude_request_id_prefixes=None):
        # trinity-enterprise#611: ids + endings for the Execution Context line.
        return self._operator_queue_ops.list_recent_endings_for_agent(
            agent_name, since, limit,
            exclude_request_id_prefixes=exclude_request_id_prefixes,
        )

    def list_operator_queue_items(self, **kwargs):
        return self._operator_queue_ops.list_items(**kwargs)

    def count_operator_queue_items(self, **kwargs):
        return self._operator_queue_ops.count_items(**kwargs)

    def list_operator_queue_agent_names(self, **kwargs):
        return self._operator_queue_ops.list_item_agent_names(**kwargs)

    def list_operator_queue_items_walk(self, **kwargs):
        # trinity-enterprise#815: one page of a cursor walk, `(item, key)` pairs.
        return self._operator_queue_ops.list_items_walk(**kwargs)

    def operator_queue_walk_alert_priorities(self, **kwargs):
        return self._operator_queue_ops.walk_alert_priorities(**kwargs)

    def respond_to_operator_queue_item(self, item_id, response, response_text,
                                        responded_by_id, responded_by_email,
                                        divergence_acknowledged=False, terminal=False,
                                        expect_address=None, answered_via=None):
        # trinity-enterprise#1096: `expect_address` adds the address to the CAS.
        return self._operator_queue_ops.respond_to_item(
            item_id, response, response_text, responded_by_id, responded_by_email,
            divergence_acknowledged=divergence_acknowledged, terminal=terminal,
            expect_address=expect_address, answered_via=answered_via,
        )

    def withdraw_operator_queue_item(self, agent_name, item_id, *, reason, ended_for=None):
        # trinity-enterprise#901: the agent ends its own pending ask, no successor.
        return self._operator_queue_ops.withdraw_item(
            agent_name, item_id, reason=reason, ended_for=ended_for)

    def cancel_operator_queue_item(self, item_id, *, disposed_by_email, reason=None,
                                   disposition="cancelled", expect_address=None):
        # trinity-enterprise#611: CAS + endings ledger; a lost race carries
        # `_status_conflict` (the mirror of respond). ent#748: `dismissed`.
        return self._operator_queue_ops.cancel_item(
            item_id, disposed_by_email=disposed_by_email, reason=reason,
            disposition=disposition, expect_address=expect_address,
        )

    def drop_operator_queue_addressee(self, item_id, email):
        # trinity-enterprise#981: one person off a row's address; the row stays
        # for its other addressees. A boolean: did anything change.
        return self._operator_queue_ops.drop_addressee(item_id, email)

    def set_operator_queue_discussion_link(self, item_id, key, chat_id):
        # trinity-enterprise#747: link a pending ask to its discussion chat, once.
        return self._operator_queue_ops.set_discussion_link(item_id, key, chat_id)

    def read_operator_queue_address(self, item_id):
        # trinity-enterprise#1095: one row's address columns as stored (raw).
        return self._operator_queue_ops.read_address(item_id)

    def list_pending_role_addressed_operator_queue_items(self, agent_name, to_role):
        # trinity-enterprise#1095: the pending rows a role change moves — an
        # allowlist (the agent's raises, gated-skill approvals), raw address.
        return self._operator_queue_ops.list_pending_role_addressed(agent_name, to_role)

    def list_pending_gate_cards(self, agent_name):
        # trinity-enterprise#1630: gated-skill approvals put to another role.
        return self._operator_queue_ops.list_pending_gate_cards(agent_name)

    def readdress_operator_queue_item(self, item_id, people, single, *, expect_single,
                                      expect_resolved_raw, context=None, expect_context_raw=None):
        # trinity-enterprise#1095: rewrite a pending row's audience under CAS.
        return self._operator_queue_ops.readdress(
            item_id, people, single, expect_single=expect_single,
            expect_resolved_raw=expect_resolved_raw, context=context,
            expect_context_raw=expect_context_raw)

    def bulk_cancel_operator_queue_items(self, ids, accessible_agent_names=None, *,
                                         disposed_by_email, reason=None):
        # trinity-enterprise#611: returns {"batch_id", "rows"} — the rows THIS
        # sweep ended, never the ids it was asked to end.
        return self._operator_queue_ops.bulk_cancel_items(
            ids, accessible_agent_names,
            disposed_by_email=disposed_by_email, reason=reason,
        )

    def clear_resolved_operator_queue_items(self, agent_name=None,
                                            accessible_agent_names=None):
        return self._operator_queue_ops.clear_resolved_items(
            agent_name, accessible_agent_names
        )

    def get_operator_queue_terminal_for_agent(self, agent_name, limit=200):
        return self._operator_queue_ops.get_terminal_items_for_agent(
            agent_name, limit
        )

    # #2915 — sync honesty (leader-locked poller writers + the header counts)
    def get_operator_queue_sync_index_for_agent(self, agent_name):
        return self._operator_queue_ops.get_sync_index_for_agent(agent_name)

    def set_operator_queue_sync_state(self, item_id, state, detail, now):
        return self._operator_queue_ops.set_sync_state(item_id, state, detail, now)

    def refresh_operator_queue_last_confirmed(self, agent_name, now, older_than):
        return self._operator_queue_ops.refresh_last_confirmed(agent_name, now, older_than)

    def set_operator_queue_delivery_state(self, item_id, state, detail, now):
        return self._operator_queue_ops.set_delivery_state(item_id, state, detail, now)

    # abilityai/trinity-enterprise#1108 AC #4 — the answer wake's status
    def set_operator_queue_wake_state(self, item_id, state):
        return self._operator_queue_ops.set_wake_state(item_id, state)

    def list_operator_queue_pending_wakes(self, agent_name):
        return self._operator_queue_ops.list_pending_wakes_for_agent(agent_name)

    def mark_operator_queue_wakes_woken(self, agent_name, request_ids):
        return self._operator_queue_ops.mark_wakes_woken(agent_name, request_ids)

    def mark_operator_queue_unconfirmed(self, detail, now, agent_name=None, exclude_agents=None,
                                        exclude_request_id_prefixes=None):
        return self._operator_queue_ops.mark_unconfirmed(
            detail, now, agent_name=agent_name, exclude_agents=exclude_agents,
            exclude_request_id_prefixes=exclude_request_id_prefixes,
        )

    def mark_operator_queue_undelivered_for_stopped_agents(self, now, *, running_agents,
                                                           exclude_request_id_prefixes=None):
        return self._operator_queue_ops.mark_undelivered_for_stopped_agents(
            now, running_agents=running_agents,
            exclude_request_id_prefixes=exclude_request_id_prefixes,
        )

    def count_operator_queue_flags(self, accessible_agent_names=None):
        return self._operator_queue_ops.count_flags(accessible_agent_names)

    def mark_operator_queue_acknowledged(self, agent_name, item_id):
        # #1631: agent-scoped — item_id is the agent's request_id, not the uuid.
        return self._operator_queue_ops.mark_acknowledged(agent_name, item_id)

    # #3246 — platform alerts: one pending row per (agent, subject)
    def find_pending_operator_queue_by_subject(self, agent_name, subject):
        return self._operator_queue_ops.find_pending_by_subject(agent_name, subject)

    def list_pending_operator_queue_by_subject_prefix(self, subject_prefix):
        # #4635: one emitter's open alerts across agents (the stall reconcile).
        return self._operator_queue_ops.list_pending_by_subject_prefix(subject_prefix)

    def find_person_ended_operator_queue_by_subject(self, agent_name, subject, since):
        return self._operator_queue_ops.find_person_ended_by_subject(agent_name, subject, since)

    def create_platform_operator_queue_item(self, agent_name, item, *, subject,
                                            max_pending_for_type=None, keep_text=False,
                                            snooze_since=None, snoozed=None):
        # Returns {"outcome": created|updated|snoozed|refused_at_budget, "row", "changed"}.
        return self._operator_queue_ops.create_platform_item(
            agent_name, item, subject=subject, max_pending_for_type=max_pending_for_type,
            keep_text=keep_text, snooze_since=snooze_since, snoozed=snoozed,
        )

    def end_operator_queue_items_by_platform(self, ids, *, reason, batch_id=None):
        # Returns {"batch_id", "rows"} — the rows THIS call ended (CAS-won).
        return self._operator_queue_ops.end_items_by_platform(ids, reason=reason, batch_id=batch_id)

    def mark_operator_queue_expired(self):
        # trinity-enterprise#611: returns the rows this sweep ended (was a count).
        return self._operator_queue_ops.mark_expired()

    def get_operator_queue_stats(self, **kwargs):
        return self._operator_queue_ops.get_stats(**kwargs)

    def get_operator_queue_responded_for_agent(self, agent_name):
        return self._operator_queue_ops.get_responded_items_for_agent(agent_name)

    def operator_queue_item_exists(self, agent_name, item_id):
        # #1631: agent-scoped — item_id is the agent's request_id, not the uuid.
        return self._operator_queue_ops.item_exists(agent_name, item_id)

    def count_operator_queue_pending_for_agent(self, agent_name, item_type=None,
                                               exclude_request_id_prefixes=None):
        # #1632: DB-measured per-agent pending depth — the primary ingestion cap.
        # #1677: optional item_type = the per-(agent, type) platform-alert
        # budget read. The pass-through is load-bearing — a missed delegation
        # plus the helper's swallow voids the budget while monkeypatched tests
        # stay green (pinned by test_1677's real-facade test). #3130: the
        # prefixes leave platform rows out of the agent's own cap.
        return self._operator_queue_ops.count_pending_for_agent(
            agent_name, item_type=item_type,
            exclude_request_id_prefixes=exclude_request_id_prefixes,
        )

    # =========================================================================
    # Agent Event Subscriptions (delegated to db/event_subscriptions.py) - EVT-001
    # =========================================================================

    def create_event_subscription(self, subscriber_agent, data, created_by):
        return self._event_subscription_ops.create_subscription(subscriber_agent, data, created_by)

    def get_event_subscription(self, subscription_id):
        return self._event_subscription_ops.get_subscription(subscription_id)

    def list_event_subscriptions(self, subscriber_agent=None, source_agent=None, enabled_only=False, limit=100):
        return self._event_subscription_ops.list_subscriptions(subscriber_agent, source_agent, enabled_only, limit)

    def update_event_subscription(self, subscription_id, event_type=None, target_message=None, enabled=None):
        return self._event_subscription_ops.update_subscription(subscription_id, event_type, target_message, enabled)

    def delete_event_subscription(self, subscription_id):
        return self._event_subscription_ops.delete_subscription(subscription_id)

    def delete_agent_event_subscriptions(self, agent_name):
        return self._event_subscription_ops.delete_agent_subscriptions(agent_name)

    def find_matching_event_subscriptions(self, source_agent, event_type):
        return self._event_subscription_ops.find_matching_subscriptions(source_agent, event_type)

    def create_agent_event(self, source_agent, event_type, payload=None, subscriptions_triggered=0):
        return self._event_subscription_ops.create_event(source_agent, event_type, payload, subscriptions_triggered)

    def list_agent_events(self, source_agent=None, event_type=None, limit=50, agent_names=None):
        return self._event_subscription_ops.list_events(
            source_agent, event_type, limit, agent_names=agent_names
        )

    # =========================================================================
    # Access Requests (Issue #311)
    # =========================================================================

    def upsert_access_request(self, agent_name: str, email: str, channel: str = None, identity: dict = None):
        return self._access_request_ops.upsert_pending(agent_name, email, channel, identity)

    def list_access_requests_by_requester(self, channel: str, channel_user_id: str):
        return self._access_request_ops.list_by_requester(channel, channel_user_id)

    def list_access_requests(self, agent_name: str, status: str = "pending"):
        return self._access_request_ops.list_for_agent(agent_name, status)

    def get_access_request(self, request_id: str):
        return self._access_request_ops.get(request_id)

    def decide_access_request(self, request_id: str, approve: bool, decided_by_user_id: int):
        return self._access_request_ops.decide(request_id, approve, decided_by_user_id)

    def delete_access_requests_for_agent(self, agent_name: str):
        return self._access_request_ops.delete_for_agent(agent_name)

    # =========================================================================
    # Channel client blocks (trinity-enterprise#21)
    # =========================================================================

    def block_channel_client(self, agent_name, channel, client_id, blocked_by_id, blocked_by_email, reason=None):
        return self._channel_client_block_ops.block(
            agent_name, channel, client_id, blocked_by_id, blocked_by_email, reason)

    def unblock_channel_client(self, agent_name, channel, client_id):
        return self._channel_client_block_ops.unblock(agent_name, channel, client_id)

    def is_channel_client_blocked(self, agent_name, channel, client_id):
        return self._channel_client_block_ops.is_blocked(agent_name, channel, client_id)

    def list_channel_client_blocks(self, agent_name):
        return self._channel_client_block_ops.list_for_agent(agent_name)

    # =========================================================================
    # Platform Audit Log (SEC-001 / Issue #20 — Phase 1)
    # =========================================================================

    def create_audit_entry(self, entry: dict):
        """Insert an audit log entry (append-only)."""
        return self._audit_ops.create_audit_entry(entry)

    def create_audit_entry_chained(self, entry: dict, compute_hash):
        """Insert a HASH-CHAINED audit entry (#2015).

        The pass-through the facade was missing: `platform_audit_service` calls
        `db.create_audit_entry_chained(...)`, and without this the hash-chained
        write path raises `AttributeError` the first time the chain is enabled —
        i.e. the integrity control fails exactly when it is switched on. Caught
        by `test_database_facade_delegation`, which is why that guard exists.
        """
        return self._audit_ops.create_audit_entry_chained(entry, compute_hash)

    def get_audit_entries(self, **filters):
        """Query audit entries with optional filters. See PlatformAuditOperations for kwargs."""
        return self._audit_ops.get_audit_entries(**filters)

    def count_audit_entries(self, **filters):
        """Count audit entries matching a filter (independent of limit/offset)."""
        return self._audit_ops.count_audit_entries(**filters)

    def get_audit_entry(self, event_id: str):
        """Fetch a single audit entry by its event_id (UUID)."""
        return self._audit_ops.get_audit_entry(event_id)

    def get_audit_entries_range(self, start_id: int, end_id: int):
        """Fetch entries by primary-key range (used by hash-chain verification in Phase 4)."""
        return self._audit_ops.get_audit_entries_range(start_id, end_id)

    def get_audit_stats(self, start_time: str = None, end_time: str = None):
        """Aggregate counts by event_type and actor_type for the dashboard."""
        return self._audit_ops.get_audit_stats(start_time=start_time, end_time=end_time)

    def get_audit_heatmap(
        self,
        start_time: str = None,
        end_time: str = None,
        event_type: str = None,
        actor_type: str = None,
    ):
        """Bucket audit rows into a 7×24 dow×hour heatmap grid (#941 v3)."""
        return self._audit_ops.get_audit_heatmap(
            start_time=start_time,
            end_time=end_time,
            event_type=event_type,
            actor_type=actor_type,
        )

    def get_audit_calendar(
        self,
        start_time: str = None,
        end_time: str = None,
        event_type: str = None,
        actor_type: str = None,
    ):
        """Per-day audit counts for the GitHub-style calendar (#941 v3.1)."""
        return self._audit_ops.get_audit_calendar(
            start_time=start_time,
            end_time=end_time,
            event_type=event_type,
            actor_type=actor_type,
        )

    def get_distinct_event_types(self):
        """Distinct event_type values across audit_log (sorted)."""
        return self._audit_ops.get_distinct_event_types()

    def get_distinct_actor_types(self):
        """Distinct actor_type values across audit_log (sorted)."""
        return self._audit_ops.get_distinct_actor_types()

    def prune_audit_log(self, retention_days: int) -> int:
        """Delete audit_log entries older than ``retention_days``. Returns count removed."""
        return self._audit_ops.prune_audit_log(retention_days)

    # =========================================================================
    # Canary Invariant Violations (CANARY-001 / Issue #411 — Phase 1)
    # =========================================================================

    def insert_canary_violation(
        self,
        invariant_id: str,
        tier: str,
        severity: str,
        snapshot_time: str,
        observed_state: dict,
        signal_query: str = None,
    ) -> int:
        """Insert a violation row from the canary harness; returns row id."""
        return self._canary_ops.insert_violation(
            invariant_id=invariant_id,
            tier=tier,
            severity=severity,
            snapshot_time=snapshot_time,
            observed_state=observed_state,
            signal_query=signal_query,
        )

    def list_canary_violations(self, **filters):
        """Query violations with optional filters (newest first). See CanaryOperations."""
        return self._canary_ops.list_violations(**filters)

    def count_canary_violations(self, **filters):
        """Count violations matching filters (independent of limit/offset)."""
        return self._canary_ops.count_violations(**filters)

    def get_canary_violation(self, violation_id: int):
        """Fetch a single violation by id."""
        return self._canary_ops.get_violation(violation_id)

    def get_latest_canary_violation_per_invariant(self):
        """Latest violation per invariant_id; used for green→red transition detection."""
        return self._canary_ops.get_latest_per_invariant()

    def get_canary_stats(self, start_time: str = None, end_time: str = None):
        """Aggregate canary violation counts by invariant_id and severity."""
        return self._canary_ops.stats_by_invariant(start_time=start_time, end_time=end_time)

    # =========================================================================
    # Agent compatibility results (#668 — delegated to db/compatibility.py)
    # =========================================================================

    def upsert_compatibility_result(self, agent_name: str, **kwargs):
        """Upsert the latest compatibility snapshot for an agent. See CompatibilityOperations."""
        return self._compatibility_ops.upsert_result(agent_name, **kwargs)

    def get_compatibility_result(self, agent_name: str):
        """Fetch the latest persisted compatibility report for an agent (or None)."""
        return self._compatibility_ops.get_result(agent_name)

    def count_agents_with_hard_compatibility_findings(self) -> int:
        """Fleet aggregation: number of agents with ≥1 HARD compatibility finding."""
        return self._compatibility_ops.count_agents_with_hard_findings()

    # =========================================================================
    # Declared metric registry (ent#477 — delegated to db/metric_definitions.py)
    # =========================================================================
    #
    # `DatabaseManager` delegates BY NAME — there is no `__getattr__` passthrough
    # — so a method reachable only through `db.<name>(...)` must be listed here
    # or it `AttributeError`s at runtime while every mocked test stays green
    # (learning 2026-07-06). `test_ent477_metric_registry.py` derives the
    # required set by scanning `services/metric_registry.py` for `db.<name>(`.

    def list_metric_definitions(self, agent_name: str, include_retired: bool = False):
        """Declared metric definitions for an agent. See MetricDefinitionOperations."""
        return self._metric_definition_ops.list_for_agent(
            agent_name, include_retired=include_retired
        )

    def metric_declarations_elsewhere(self, agent_name, names):
        """Metric names the owner's other agents actively declare, with their
        agreed label (ent#843). See MetricDefinitionOperations."""
        return self._metric_definition_ops.declarations_elsewhere(agent_name, list(names))

    def reconcile_metric_definitions(self, agent_name: str, declared, source: str):
        """Set-diff the declared metrics into the registry; returns a summary dict."""
        return self._metric_definition_ops.reconcile(agent_name, declared, source)

    # -------------------------------------------------------------------------
    # Recorded metric points (trinity-enterprise#478 — db/metric_points.py)
    # -------------------------------------------------------------------------

    def insert_metric_points(self, agent_name: str, rows):
        """Insert or restate validated points; returns `PointWriteCounts`
        (`recorded`, `deduplicated`, `corrected` — ent#729)."""
        return self._metric_point_ops.insert_points(agent_name, rows)

    def count_metric_points_today(
        self, agent_name: str, day_start_iso: str, limit: int
    ) -> int:
        """Points this agent wrote since `day_start_iso`, counted to `limit`."""
        return self._metric_point_ops.count_points_today(
            agent_name, day_start_iso, limit
        )

    def metric_point_usage(self, agent_name: str, metric: str, limit: int):
        """`(count to limit, newest ts)` for one metric — the retire check (ent#1006)."""
        return self._metric_point_ops.point_usage(agent_name, metric, limit)

    def latest_metric_points(
        self, agent_name: str, metric_names, per_metric_limit: int = 200
    ):
        """Newest-N points per named metric (ent#479 read). See MetricPointOperations."""
        return self._metric_point_ops.latest_points_for(
            agent_name, list(metric_names), per_metric_limit
        )

    def metric_series_points(
        self,
        agent_name: str,
        metric: str,
        since_iso: str,
        until_iso=None,
        limit: int = 2000,
    ):
        """One metric's points inside a window, newest first, `limit + 1` deep."""
        return self._metric_point_ops.series_points(
            agent_name, metric, since_iso, until_iso, limit
        )

    def metric_series_points_for_dims(
        self,
        agent_name: str,
        metric: str,
        dims,
        absent_keys,
        since_iso: str,
        limit: int,
    ):
        """One dimension series' newest points since `since_iso` (#3293)."""
        return self._metric_point_ops.series_points_for_dims(
            agent_name, metric, dict(dims), list(absent_keys), since_iso, limit
        )

    def count_metric_points_candidates(self, retention_days: int, limit: int) -> int:
        """Bounded count of points older than the window (#1644 guard)."""
        return self._metric_point_ops.count_metric_points_candidates(
            retention_days, limit
        )

    def prune_metric_points(
        self, retention_days: int = 365, chunk_size: int = 5000
    ) -> int:
        """Delete points older than the window, bounded per call."""
        return self._metric_point_ops.prune_metric_points(
            retention_days, chunk_size
        )

    # -------------------------------------------------------------------------
    # Guardrail events (trinity-enterprise#165 — db/guardrail_events.py)
    # -------------------------------------------------------------------------

    def insert_guardrail_events(self, agent_name: str, rows):
        """Insert normalized events; returns `(accepted, duplicates)`."""
        return self._guardrail_event_ops.insert_events(agent_name, rows)

    def list_guardrail_events(self, agent_name: str, **filters):
        """Newest-first rows for one agent. See GuardrailEventOperations.list_events."""
        return self._guardrail_event_ops.list_events(agent_name, **filters)

    def latest_guardrail_event_received_at(self, agent_name: str):
        """When the newest stored event for this agent arrived, or None."""
        return self._guardrail_event_ops.latest_received_at(agent_name)

    def earliest_guardrail_event_received_at(self, agent_name: str):
        """When the oldest stored event for this agent arrived, or None."""
        return self._guardrail_event_ops.earliest_received_at(agent_name)

    def guardrail_event_received_bounds_by_agent(self, agent_names):
        """`{agent: (oldest, newest received_at)}` for the named agents that have rows."""
        return self._guardrail_event_ops.received_at_bounds_by_agent(agent_names)

    def count_guardrail_events_by_execution(self, agent_name: str, execution_ids):
        """`(execution_id, kind, hook, code, n)` groups for this agent's rows."""
        return self._guardrail_event_ops.count_by_execution(agent_name, execution_ids)

    def count_guardrail_events_by_agent(self, since: str, agent_names=None):
        """`(agent_name, kind, n)` groups for rows at or after `since`."""
        return self._guardrail_event_ops.count_by_agent(since, agent_names)

    def count_guardrail_event_candidates(self, retention_days: int, limit: int) -> int:
        """Bounded count of rows past the window (#1644 guard)."""
        return self._guardrail_event_ops.count_guardrail_event_candidates(retention_days, limit)

    def prune_guardrail_events(self, retention_days: int = 90, chunk_size: int = 5000) -> int:
        """Delete rows past the window, bounded per call."""
        return self._guardrail_event_ops.prune_guardrail_events(retention_days, chunk_size)

    # =========================================================================
    # Idempotency keys (RELIABILITY-006, #525 — delegated to db/idempotency.py)
    # =========================================================================

    def idempotency_claim(self, scope: str, key: str, ttl_hours: int = 24, **intent) -> dict:
        """Atomically claim (scope, key). See IdempotencyOperations.claim."""
        return self._idempotency_ops.claim(scope, key, ttl_hours=ttl_hours, **intent)

    def idempotency_peek(self, scope: str, key: str, ttl_hours: int = 24):
        """Read (scope, key) without claiming it. See IdempotencyOperations.peek."""
        return self._idempotency_ops.peek(scope, key, ttl_hours=ttl_hours)

    def idempotency_attach_execution(self, scope: str, key: str, execution_id: str, *, claim_token=None) -> None:
        """Record the execution_id for an in-flight idempotency claim."""
        return self._idempotency_ops.attach_execution(scope, key, execution_id, claim_token=claim_token)

    def idempotency_complete(self, scope: str, key: str, execution_id, snapshot, *, claim_token=None) -> None:
        """Mark an idempotency claim completed and store the replay snapshot."""
        return self._idempotency_ops.complete(scope, key, execution_id, snapshot, claim_token=claim_token)

    def idempotency_release(self, scope: str, key: str, *, claim_token=None) -> None:
        """Delete an in-flight idempotency claim so a failed attempt can retry."""
        return self._idempotency_ops.release(scope, key, claim_token=claim_token)

    def idempotency_reclaim_in_flight(self, scope: str, key: str, claim_token) -> bool:
        """Compare-and-delete a stale in_flight claim still owned by claim_token (#3298)."""
        return self._idempotency_ops.reclaim_in_flight(scope, key, claim_token)

    def idempotency_discard_completed(self, scope: str, key: str) -> None:
        """Delete a completed replay row whose recorded resource is gone (#2040 F3)."""
        return self._idempotency_ops.discard_completed(scope, key)

    def idempotency_discard_completed_if_execution(self, scope: str, key: str, execution_id: str) -> bool:
        """Compare-and-delete a completed row still naming execution_id (#3245)."""
        return self._idempotency_ops.discard_completed_if_execution(scope, key, execution_id)

    def idempotency_purge_expired(self, ttl_hours: int = 24) -> int:
        """Purge idempotency rows older than ttl_hours. Returns rows removed."""
        return self._idempotency_ops.purge_expired(ttl_hours=ttl_hours)

    # ---- Fan-out batch (#2524) ---------------------------------------------


    def count_fan_out_open(self, fan_out_id: str) -> int:
        return self._schedule_ops.count_fan_out_open(fan_out_id)

    # =========================================================================
    # Sequential Agent Loops (delegated to db/loops.py) - #740
    # =========================================================================

    def create_loop(self, *args, **kwargs):
        return self._loop_ops.create_loop(*args, **kwargs)

    def get_loop(self, loop_id: str):
        return self._loop_ops.get_loop(loop_id)

    def mark_loop_running(self, loop_id: str):
        return self._loop_ops.mark_loop_running(loop_id)

    def update_loop_progress(self, loop_id: str, *, runs_completed: int, last_response, failed_runs=None):
        return self._loop_ops.update_loop_progress(
            loop_id, runs_completed=runs_completed, last_response=last_response,
            failed_runs=failed_runs,
        )

    def finalize_loop(self, loop_id: str, *, status: str, stop_reason: str, error=None, failed_runs=None):
        return self._loop_ops.finalize_loop(
            loop_id, status=status, stop_reason=stop_reason, error=error,
            failed_runs=failed_runs,
        )

    def list_loops_for_agent(self, agent_name: str, *, status=None, limit: int = 50):
        return self._loop_ops.list_loops_for_agent(agent_name, status=status, limit=limit)

    def list_non_terminal_loops(self):
        return self._loop_ops.list_non_terminal_loops()

    def start_loop_run(self, loop_id: str, run_number: int, *, execution_id=None) -> Optional[str]:
        return self._loop_ops.start_loop_run(loop_id, run_number, execution_id=execution_id)

    def finalize_loop_run(self, run_id: str, **kwargs) -> bool:
        return self._loop_ops.finalize_loop_run(run_id, **kwargs)

    def list_loop_runs(self, loop_id: str):
        return self._loop_ops.list_runs(loop_id)

    def list_loop_runs_for_loops(self, loop_ids):
        # #4672: the batch form of `list_loop_runs`.
        return self._loop_ops.list_runs_for_loops(loop_ids)

    # ---- Terminal-driven advance (#2523) -----------------------------------

    def get_loop_run_by_execution(self, execution_id: str):
        return self._loop_ops.get_run_by_execution(execution_id)

    def claim_loop_advance(self, loop_id: str, run_number: int) -> bool:
        return self._loop_ops.claim_loop_advance(loop_id, run_number)

    def request_loop_stop(self, loop_id: str) -> bool:
        return self._loop_ops.request_loop_stop(loop_id)

    def schedule_loop_next_run(self, loop_id: str, next_run_at: str):
        return self._loop_ops.schedule_next_run(loop_id, next_run_at)

    def rearm_lost_dispatch(self, loop_id: str, *, due_for):
        return self._loop_ops.rearm_lost_dispatch(loop_id, due_for=due_for)

    def claim_due_loop(self, loop_id: str, next_run_at: str) -> bool:
        return self._loop_ops.claim_due_loop(loop_id, next_run_at)

    def list_due_loops(self, now: str, *, limit: int = 100):
        return self._loop_ops.list_due_loops(now, limit=limit)


    # =========================================================================
    # Terms acceptances (trinity-enterprise#1107 — delegated to db/terms.py)
    # =========================================================================

    def insert_terms_acceptance(self, user_id, email, terms_version: str, accepted_at: str,
                                *, door=None, actor_ip=None):
        return self._terms_ops.insert_terms_acceptance(
            user_id, email, terms_version, accepted_at, door=door, actor_ip=actor_ip
        )

    def get_terms_acceptance(self, user_id: int, terms_version: str):
        return self._terms_ops.get_terms_acceptance(user_id, terms_version)

    def get_terms_acceptance_by_email(self, email: str, terms_version: str):
        return self._terms_ops.get_terms_acceptance_by_email(email, terms_version)

    def terms_acceptances_for_user(self, user_id: int):
        return self._terms_ops.terms_acceptances_for_user(user_id)

    def terms_acceptances_for_email(self, email: str):
        return self._terms_ops.terms_acceptances_for_email(email)

    def list_terms_acceptances(self, limit: int = 200):
        return self._terms_ops.list_terms_acceptances(limit)


# Global database manager instance
db = DatabaseManager()
