"""
Scheduler service configuration.

All configuration is loaded from environment variables with sensible defaults.
"""

import os
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlparse


def _require_redis_url() -> str:
    """Read REDIS_URL and fail fast if it lacks credentials (Issue #589)."""
    url = os.getenv("REDIS_URL", "")
    parsed = urlparse(url) if url else None
    if not url or not parsed or not parsed.username or not parsed.password:
        raise RuntimeError(
            "REDIS_URL must include credentials (redis://user:password@host:port). "
            "Generate passwords with: openssl rand -hex 24. "
            "See docs/migrations/REDIS_AUTH.md for details."
        )
    return url


@dataclass
class SchedulerConfig:
    """Configuration for the scheduler service."""

    # Database
    database_path: str = field(default_factory=lambda: os.getenv(
        "DATABASE_PATH", "/data/trinity.db"
    ))

    # Redis — must embed credentials; no fallback default (Issue #589)
    redis_url: str = field(default_factory=_require_redis_url)

    # Lock settings
    lock_timeout: int = field(default_factory=lambda: int(os.getenv(
        "LOCK_TIMEOUT", "600"
    )))  # 10 minutes default
    lock_auto_renewal: bool = field(default_factory=lambda: os.getenv(
        "LOCK_AUTO_RENEWAL", "true"
    ).lower() == "true")

    # Health server
    health_port: int = field(default_factory=lambda: int(os.getenv(
        "HEALTH_PORT", "8001"
    )))
    health_host: str = field(default_factory=lambda: os.getenv(
        "HEALTH_HOST", "0.0.0.0"
    ))

    # Scheduler settings
    default_timezone: str = field(default_factory=lambda: os.getenv(
        "DEFAULT_TIMEZONE", "UTC"
    ))
    schedule_reload_interval: int = field(default_factory=lambda: int(os.getenv(
        "SCHEDULE_RELOAD_INTERVAL", "60"
    )))  # seconds

    # Agent communication
    agent_timeout: float = field(default_factory=lambda: float(os.getenv(
        "AGENT_TIMEOUT", "900"
    )))  # 15 minutes

    # Polling interval for async task completion (SCHED-ASYNC-001)
    poll_interval: int = field(default_factory=lambda: int(os.getenv(
        "POLL_INTERVAL", "10"
    )))  # seconds between DB polls while waiting for task completion

    # Grace seconds added to task timeout for slot acquisition + finalize.
    # Extracted from a literal so tests can override via config patching (#415).
    poll_deadline_buffer: float = field(default_factory=lambda: float(os.getenv(
        "POLL_DEADLINE_BUFFER", "60"
    )))

    # Dispatch deadline for the scheduler→backend POST /api/internal/execute-task
    # round-trip. The async endpoint normally returns ~instantly; reaching this
    # ceiling means the backend did not RESPOND in time (event-loop stall under
    # fan-out). NOTE: outcome is UNKNOWN, not "rejected" — the backend spawns the
    # bg task before replying (internal.py), so a timeout may mean the task is
    # already running (it then becomes an orphan recovered by the cleanup service;
    # see the D4 follow-up). Lifted from a literal (#1022) so the deadline is
    # tunable + "dispatch timed out" is distinguishable from "task ran long".
    dispatch_timeout: float = field(default_factory=lambda: float(os.getenv(
        "DISPATCH_TIMEOUT", "30"
    )))

    # Pre-check hook deadline (agent-side hook is 60s; this is the backend-call ceiling
    # with headroom). Same backend stall that times out dispatch also times out the
    # pre-check; lifted from the 70.0 literal (#1022, D1) for tunability. Fail-open —
    # a pre-check timeout never produces a failed row, it just fires the schedule.
    pre_check_timeout: float = field(default_factory=lambda: float(os.getenv(
        "PRE_CHECK_TIMEOUT", "70"
    )))

    # trinity-enterprise#689: the readiness verdict is a stamp read plus, for an
    # unstamped agent, a ≤3 s template read. Fail-open — a timeout fires.
    readiness_check_timeout: float = field(default_factory=lambda: float(os.getenv(
        "READINESS_CHECK_TIMEOUT", "5"
    )))

    # #4891: the backend's run-state read before a cron fire / reminder (a
    # Docker lookup + one Redis GET). Fail-open past it.
    run_state_check_timeout: float = field(default_factory=lambda: float(os.getenv(
        "RUN_STATE_CHECK_TIMEOUT", "5"
    )))

    # Misfire grace time — how long after a missed trigger APScheduler will
    # still execute the job.  Default 30s is far too low for weekly cron jobs
    # whose container may restart.  3600s (1 hour) gives ample runway.
    misfire_grace_time: int = field(default_factory=lambda: int(os.getenv(
        "MISFIRE_GRACE_TIME", "3600"
    )))  # seconds (Issue #145)

    # #1296: bounded fire attempts for a self-reminder. A clean pre-start
    # dispatch failure (503 warmup / connection error — the task never started)
    # releases firing→pending for the reconcile to retry; after this many
    # attempts the reminder is marked terminal `failed` (visible in list) so a
    # permanently-broken target doesn't retry forever.
    max_reminder_fire_attempts: int = field(default_factory=lambda: int(os.getenv(
        "MAX_REMINDER_FIRE_ATTEMPTS", "3"
    )))

    # Backend API (task dispatch, pre-checks, reminders)
    backend_url: str = field(default_factory=lambda: os.getenv(
        "BACKEND_URL", "http://backend:8000"
    ))

    # Internal API shared secret (C-003) - must match backend's INTERNAL_API_SECRET or SECRET_KEY
    internal_api_secret: str = field(default_factory=lambda: os.getenv(
        "INTERNAL_API_SECRET", ""
    ))

    # Logging
    log_level: str = field(default_factory=lambda: os.getenv(
        "LOG_LEVEL", "INFO"
    ))

    @classmethod
    def from_env(cls) -> "SchedulerConfig":
        """Create config from environment variables."""
        return cls()


# Global config instance
config = SchedulerConfig.from_env()
