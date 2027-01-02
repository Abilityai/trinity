"""
Database entity models for Trinity platform.

These are Pydantic models representing database tables and records.
For API request/response models, see models.py.
"""

from datetime import datetime
from enum import Enum
from typing import Any, Dict, Optional, List
from pydantic import BaseModel, Field, field_validator


# =========================================================================
# User Models
# =========================================================================

class UserCreate(BaseModel):
    username: str
    password: Optional[str] = None  # None for Auth0 users
    role: str = "user"
    auth0_sub: Optional[str] = None
    name: Optional[str] = None
    picture: Optional[str] = None
    email: Optional[str] = None


class User(BaseModel):
    id: int
    username: str
    role: str
    auth0_sub: Optional[str] = None
    name: Optional[str] = None
    picture: Optional[str] = None
    email: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    last_login: Optional[datetime] = None


# =========================================================================
# Agent Ownership and Sharing Models
# =========================================================================

class AgentOwnership(BaseModel):
    id: int
    agent_name: str
    owner_id: int
    owner_username: str
    created_at: datetime


class AgentShare(BaseModel):
    id: int
    agent_name: str
    shared_with_email: str  # Email of user the agent is shared with (may not exist yet)
    shared_by_id: int
    shared_by_email: str  # Email or username of who shared it
    created_at: datetime
    allow_proactive: bool = False  # Can agent send proactive messages to this user
    # trinity-enterprise#817: consented | declined | not_asked — `allow_proactive`
    # alone cannot tell "never asked" from "said no".
    proactive_consent: str = "not_asked"


class AgentOperatorAccess(BaseModel):
    """A Trinity operator (user) with access to an agent — #17 Access tab.

    Built by resolving an ``agent_sharing`` allow-list email against ``users``:
    ``status='active'`` when it resolves to an account (``username``/``role``/
    ``last_active`` populated), ``status='pending'`` for an allow-listed email
    with no account yet.
    """
    email: str
    username: Optional[str] = None
    role: Optional[str] = None
    last_active: Optional[str] = None  # ISO-Z last_login; None until first login
    status: str                        # 'active' | 'pending'
    # trinity-enterprise#459: can an invitation be emailed to this person now?
    invite_available: bool = False
    allow_proactive: bool = False
    proactive_consent: str = "not_asked"  # ent#817: consented | declined | not_asked


class AgentShareRequest(BaseModel):
    email: str  # Email of user to share with


# =========================================================================
# MCP API Key Models
# =========================================================================

class McpApiKeyCreate(BaseModel):
    name: str
    description: Optional[str] = None
    # ent#163: normally omitted → a plain `user` key. The only other value a
    # caller may request is `portal_delegate`, and the router gates that on
    # admin. Agent/connector/system keys are minted by their own code paths,
    # never by this endpoint, so they are not accepted here.
    scope: Optional[str] = None


class McpApiKey(BaseModel):
    id: str
    name: str
    description: Optional[str] = None
    key_prefix: str
    created_at: datetime
    last_used_at: Optional[datetime] = None
    usage_count: int = 0
    is_active: bool = True
    user_id: int
    username: str
    user_email: Optional[str] = None
    # Agent collaboration fields (Phase: Agent-to-Agent)
    agent_name: Optional[str] = None  # Which agent owns this key (None for user keys)
    scope: str = "user"  # "user" (external clients) or "agent" (agent-to-agent)


class McpApiKeyWithSecret(McpApiKey):
    """Only returned on creation - includes the full API key"""
    api_key: str


class McpAgentKeyCreate(BaseModel):
    """Request model for creating an agent-scoped MCP API key"""
    agent_name: str
    description: Optional[str] = None


# =========================================================================
# Schedule Models
# =========================================================================

class ScheduleCreate(BaseModel):
    """Request model for creating a schedule."""
    name: str
    cron_expression: str  # e.g., "0 9 * * *" for 9 AM daily
    message: str  # The message/task to send to the agent
    enabled: bool = True
    timezone: str = "UTC"
    description: Optional[str] = None
    # #913: None means "use the agent's `execution_timeout_seconds`". Storing
    # NULL is what makes per-agent timeout actually effective for scheduled
    # runs — the old default of 900 silently masked PUT /api/agents/{name}/timeout.
    timeout_seconds: Optional[int] = None
    allowed_tools: Optional[List[str]] = None  # None = all tools allowed
    model: Optional[str] = None  # Model override (MODEL-001). None = agent default
    # Retry configuration (RETRY-001)
    # 0 = disabled (default, #476). Set 1-5 to opt in. Scheduled agents
    # typically catch up on the next cron tick, so retries add load without
    # value during outages; users opt in when a missed tick matters.
    max_retries: int = 0
    retry_delay_seconds: int = 60  # Seconds between retries (30-600 range)
    # Validation configuration (VALIDATE-001)
    validation_enabled: bool = False  # Enable post-execution validation
    validation_prompt: Optional[str] = None  # Custom auditor instructions (None = default prompt)
    validation_timeout_seconds: int = 120  # Timeout for validation task (30-600 range)
    # ent#498: deliver this schedule's output into one person's Workspace
    # conversation with the agent. None = today's behaviour (the run terminates
    # in an execution row and nothing is delivered).
    deliver_to_workspace_email: Optional[str] = None

    @field_validator("deliver_to_workspace_email")
    @classmethod
    def _normalize_delivery_email(cls, v: Optional[str]) -> Optional[str]:
        """Normalize the delivery target, and refuse a shape that cannot be one.

        Lower-cased and stripped because that is how the portal roster stores and
        compares an address — a case difference must not become an
        "unreachable target" refusal at fire time, hours after the schedule was
        accepted.

        An empty string becomes None: "" is not a target, and letting it through
        would arm the delivery path against an address that can never resolve.

        The shape check is deliberately minimal (one `@`, no whitespace, no
        control characters) — real authorization is `agent_on_roster` at fire
        time, and a stricter regex here would only reject deliverable addresses.
        What it does buy is a NAMED 422 at write time instead of a schedule that
        looks configured and fails on its first run.
        """
        if v is None:
            return None
        s = str(v).strip().lower()
        if not s:
            return None
        if len(s) > 320:  # RFC 3696 practical ceiling
            raise ValueError("deliver_to_workspace_email is too long")
        if s.count("@") != 1 or s.startswith("@") or s.endswith("@"):
            raise ValueError("deliver_to_workspace_email must be an email address")
        if any(c.isspace() or ord(c) < 32 for c in s):
            raise ValueError(
                "deliver_to_workspace_email must not contain whitespace or "
                "control characters"
            )
        return s


class Schedule(BaseModel):
    """Schedule configuration for an agent."""
    id: str
    agent_name: str
    name: str
    cron_expression: str
    message: str
    enabled: bool
    timezone: str
    description: Optional[str] = None
    owner_id: int
    created_at: datetime
    updated_at: datetime
    last_run_at: Optional[datetime] = None
    next_run_at: Optional[datetime] = None
    # #913: NULL = inherit from agent_ownership.execution_timeout_seconds.
    timeout_seconds: Optional[int] = None
    allowed_tools: Optional[List[str]] = None  # None = all tools allowed
    model: Optional[str] = None  # Model override (MODEL-001). None = agent default
    # Retry configuration (RETRY-001). 0 = disabled (default, #476), 1-5 opt-in.
    max_retries: int = 0
    retry_delay_seconds: int = 60  # Seconds between retries (30-600 range)
    # Validation configuration (VALIDATE-001)
    validation_enabled: bool = False  # Enable post-execution validation
    validation_prompt: Optional[str] = None  # Custom auditor instructions (None = default prompt)
    validation_timeout_seconds: int = 120  # Timeout for validation task (30-600 range)
    # Webhook trigger (WEBHOOK-001 / #647 follow-up): the DB column exists and
    # is read by `webhooks.py:trigger_webhook`, but the pydantic model never
    # carried these fields — every webhook trigger raised AttributeError.
    webhook_enabled: bool = False
    webhook_token: Optional[str] = None
    # trinity-enterprise#77: optional HMAC signature auth. `webhook_auth_enabled`
    # gates verification in the public trigger; `webhook_secret_encrypted` is the
    # AES-256-GCM envelope the trigger decrypts to verify the signature. Neither
    # is ever surfaced in an API response model (the plaintext secret is returned
    # exactly once, at mint time, and never persisted in the clear).
    webhook_auth_enabled: bool = False
    webhook_secret_encrypted: Optional[str] = None
    # ent#498: the Workspace delivery target. Nullable on every existing row.
    deliver_to_workspace_email: Optional[str] = None
    # ent#1391: who each run's result is mailed to (their id; the address is
    # read from their account at each send), and why the last mail did not go.
    email_results_user_id: Optional[int] = None
    email_results_error: Optional[str] = None
    email_results_error_at: Optional[str] = None


class ScheduleExecution(BaseModel):
    """Record of a scheduled execution."""
    id: str
    schedule_id: str
    agent_name: str
    status: str  # "pending", "running", "success", "failed", "skipped"
    started_at: datetime
    completed_at: Optional[datetime] = None
    duration_ms: Optional[int] = None
    message: str
    response: Optional[str] = None
    error: Optional[str] = None
    triggered_by: str  # "schedule", "manual", "mcp", or "agent"
    # Observability fields
    context_used: Optional[int] = None  # Tokens used in context
    context_max: Optional[int] = None   # Max context window
    cost: Optional[float] = None        # Cost in USD
    tool_calls: Optional[str] = None    # JSON array of tool calls
    execution_log: Optional[str] = None # Full Claude Code execution transcript (JSON)
    # Origin tracking fields (AUDIT-001)
    source_user_id: Optional[int] = None       # User who triggered (for manual/mcp)
    source_user_email: Optional[str] = None    # User email (denormalized for queries)
    source_agent_name: Optional[str] = None    # Calling agent (for agent-to-agent)
    source_mcp_key_id: Optional[str] = None    # MCP API key ID (for mcp/agent triggers)
    source_mcp_key_name: Optional[str] = None  # MCP API key name (denormalized)
    # Session resume support (EXEC-023)
    claude_session_id: Optional[str] = None    # Claude Code session ID for --resume
    # Model selection (MODEL-001)
    model_used: Optional[str] = None           # Model used for this execution
    # Fan-out linkage (FANOUT-001)
    fan_out_id: Optional[str] = None           # Parent fan-out operation ID
    # Loop linkage (#740)
    loop_id: Optional[str] = None              # Parent agent_loops.id for sequential-loop iterations
    # Subscription usage tracking (SUB-004)
    subscription_id: Optional[str] = None      # Subscription active at record time
    # Persistent backlog (BACKLOG-001)
    queued_at: Optional[datetime] = None       # ISO timestamp for FIFO ordering when status=queued
    backlog_metadata: Optional[str] = None     # JSON blob of the full ParallelTaskRequest context
    # Retry tracking (RETRY-001)
    attempt_number: int = 1                    # Which attempt this is (1 = first try)
    retry_of_execution_id: Optional[str] = None  # Links retry to original execution
    retry_scheduled_at: Optional[datetime] = None  # When retry is scheduled (for restart recovery)
    # Validation tracking (VALIDATE-001)
    business_status: Optional[str] = None       # pending_validation, validated, failed_validation, validation_unavailable, skipped
    validated_at: Optional[datetime] = None     # When validation completed
    validation_execution_id: Optional[str] = None  # FK to the validation execution record
    validates_execution_id: Optional[str] = None   # FK to execution being validated (for validation records)
    # Auto-compact observability (Bundle B)
    compact_metadata: Optional[str] = None       # JSON list of compact events fired during this turn
    # Turn-integrity flags (#2467): JSON object with background_tasks_killed
    # (structural kill records) and/or background_tasks_pending_at_exit.
    # NULL = no evidence (healthy run or old transcript shape), never "verified healthy".
    turn_integrity: Optional[str] = None
    # Reader-race auto-retry (#678): how many times this execution was retried in-line
    # by the backend HTTPError handler. 0 = never retried; 1 = retried once (cap).
    retry_count: int = 0
    # Lease-reaper re-delivery counter (#1081 Phase 3, #429/#1402): how many times a
    # pull-claimed task's expired lease was re-queued (preserving execution_id).
    # DISTINCT from retry_count. At MAX_REDELIVERY the row is poison-parked.
    redelivery_count: int = 0
    # Channel delivery target (ent#117): populated for channel-triggered executions so
    # the send_voice_reply MCP tool can reconstruct where to deliver. NULL otherwise.
    source_channel: Optional[str] = None            # telegram | slack | whatsapp
    source_channel_chat_id: Optional[str] = None    # channel/chat/conversation id
    source_channel_thread: Optional[str] = None      # thread id (nullable within a channel)
    # ent#265: binding-agent for channel report-back — the agent whose channel
    # binding owns this execution's INHERITED context (delegation copies it down;
    # transitive across A→B→C). NULL = direct row; reporter falls back to the
    # executing agent.
    source_channel_agent: Optional[str] = None
    source_channel_client: Optional[str] = None
    # ent#555 — the canvas the user had open for this turn. Context about what
    # is being discussed; never authority over what may be read or written.
    open_canvas_id: Optional[str] = None
    # #2806 — agent-to-agent hops from a non-agent root (NULL/None = root).
    chain_depth: Optional[int] = None
    # ent#862 — verified AAuth peer identity of an inbound A2A caller
    # (`aauth:<local>@<host>`); None for bearer/non-A2A rows.
    a2a_caller_identity: Optional[str] = None
    # ent#1225 — the platform-recorded turn this row continues (a wake, an ask
    # resume or ending, a gate notice; a delegated callee's caller turn).
    continues_execution_id: Optional[str] = None
    # #1512 — JSON record of a script playbook run; None = a model run.
    script_run: Optional[str] = None
    # abilityai/trinity-enterprise#1625 — the account a channel DM, a public-link session or a keyless
    # MCP caller verified and matched at dispatch (the turn is rated as it).
    source_matched_user_id: Optional[int] = None


# =========================================================================
# Git Configuration Models
# =========================================================================

class AgentGitConfig(BaseModel):
    """Git configuration for an agent (GitHub-native agents)."""
    id: str
    agent_name: str
    github_repo: str  # e.g., "Abilityai/agent-ruby"
    working_branch: str  # e.g., "trinity/my-agent/abc123" (legacy) or "main" (source mode)
    instance_id: str  # Unique instance identifier
    source_branch: str = "main"  # Branch to pull from (default: main)
    source_mode: bool = False  # If True, track source_branch directly (no working branch)
    created_at: datetime
    last_sync_at: Optional[datetime] = None
    last_commit_sha: Optional[str] = None
    sync_enabled: bool = True
    sync_paths: Optional[str] = None  # JSON array of paths to sync
    # #389 sync health observability
    auto_sync_enabled: bool = False
    freeze_schedules_if_sync_failing: bool = False
    pull_sync_enabled: bool = False  # trinity-enterprise#703: the container's pull cycle
    # trinity-enterprise#1279: created on the repo-token provider's credential, so
    # this agent never held the platform PAT and a rebuild must not give it one.
    via_token_provider: bool = False


class GitSyncResult(BaseModel):
    """Result of a git sync operation."""
    success: bool
    commit_sha: Optional[str] = None
    message: str
    files_changed: int = 0
    branch: Optional[str] = None
    sync_time: Optional[datetime] = None
    conflict_type: Optional[str] = None  # "push_rejected", "merge_conflict", etc.
    conflict_class: Optional[str] = None  # S5 #386: operator-readable class (AHEAD_ONLY, PARALLEL_HISTORY, ...)
    # #2529 — what the per-Push `.gitignore` sweep actually did. Populated on
    # EVERY return of `git_service.sync_to_github`, success and failure alike:
    # the index mutation happens before the HTTP call, so a 409 is exactly as
    # obliged to report it as a 200. Invariant #14 does not apply here —
    # `db_models.py` is the persistence-model home and is deliberately out of
    # `test_models_centralized.py`'s router scope.
    removed_paths: List[str] = Field(default_factory=list)      # tracked -> untracked by this Push
    unignored_paths: List[str] = Field(default_factory=list)    # newly un-ignored, still untracked (advisory)
    shadowed_negations: List[str] = Field(default_factory=list)  # "!rule -> deciding managed pattern"


# =========================================================================
# Chat Session Models
# =========================================================================

class ChatSession(BaseModel):
    """Persistent chat session for an agent."""
    id: str
    agent_name: str
    user_id: int
    user_email: str
    started_at: datetime
    last_message_at: datetime
    message_count: int = 0
    total_cost: float = 0.0
    total_context_used: int = 0
    total_context_max: int = 200000  # #1521: == model_context.DEFAULT_CONTEXT_WINDOW (safe floor). Leaf model — not imported to avoid a services↔db_models cycle; only the no-metadata default.
    status: str = "active"  # "active", "closed", or "connector" (a connector key's record, #5227)
    subscription_id: Optional[str] = None  # SUB-004: subscription active when session started


class ChatMessage(BaseModel):
    """A single message in a chat session."""
    id: str
    session_id: str
    agent_name: str
    user_id: int
    user_email: str
    role: str  # "user" or "assistant"
    content: str
    timestamp: datetime
    # Observability (only for assistant messages)
    cost: Optional[float] = None
    context_used: Optional[int] = None
    context_max: Optional[int] = None
    tool_calls: Optional[str] = None  # JSON array
    execution_time_ms: Optional[int] = None
    source: Optional[str] = "text"  # "text" or "voice" (VOICE-003)
    subscription_id: Optional[str] = None  # SUB-004: snapshotted at record time
    output_tokens: Optional[int] = None  # SUB-004: output tokens for this message


# =========================================================================
# Session Tab Models (--resume-default surface; parallel to ChatSession)
# =========================================================================

class AgentSession(BaseModel):
    """Persistent session that owns a Claude Code --resume UUID."""
    id: str
    agent_name: str
    user_id: int
    user_email: str
    started_at: datetime
    last_message_at: datetime
    message_count: int = 0
    total_cost: float = 0.0
    total_context_used: int = 0
    total_context_max: int = 200000  # #1521: == model_context.DEFAULT_CONTEXT_WINDOW (safe floor). Leaf model — not imported to avoid a services↔db_models cycle; only the no-metadata default.
    status: str = "active"  # "active" | "archived" | "reset"
    subscription_id: Optional[str] = None
    cached_claude_session_id: Optional[str] = None
    last_resume_at: Optional[datetime] = None
    consecutive_resume_failures: int = 0
    compact_count: int = 0  # Running tally of auto-compact events (drives reset-memory hint)


class AgentSessionMessage(BaseModel):
    """A single message in an agent session (Session tab)."""
    id: str
    session_id: str
    agent_name: str
    user_id: int
    user_email: str
    role: str  # "user" or "assistant"
    content: str
    timestamp: datetime
    cost: Optional[float] = None
    context_used: Optional[int] = None
    context_max: Optional[int] = None
    cache_read_tokens: Optional[int] = None
    tool_calls: Optional[str] = None  # JSON array
    execution_time_ms: Optional[int] = None
    claude_session_id: Optional[str] = None  # actual Claude UUID this turn ran under
    compact_metadata: Optional[str] = None   # JSON list of compact events fired during this turn


class SessionMessageInsert(BaseModel):
    """Request object for inserting an agent-session message (#1027).

    Replaces the 16-positional-arg signature of
    ``SessionOperations.add_session_message`` so call sites name every field and
    can't transpose positional args. The 6 identity/content fields are required;
    the rest are per-turn observability/compaction metadata with safe defaults.
    """
    session_id: str
    agent_name: str
    user_id: int
    user_email: str
    role: str  # "user" or "assistant"
    content: str
    cost: Optional[float] = None
    context_used: Optional[int] = None
    context_max: Optional[int] = None
    cache_read_tokens: Optional[int] = None
    tool_calls: Optional[str] = None  # JSON array
    execution_time_ms: Optional[int] = None
    claude_session_id: Optional[str] = None
    compact_metadata: Optional[str] = None  # JSON list of compact events
    compact_event_count: int = 0


# =========================================================================
# Agent Permission Models (Phase 9.10: Agent-to-Agent Permissions)
# =========================================================================

class AgentPermission(BaseModel):
    """Permission for one agent to communicate with another."""
    id: int
    source_agent: str  # The agent making calls
    target_agent: str  # The agent being called
    created_at: datetime
    created_by: str  # Username of who set the permission


class AgentPermissionInfo(BaseModel):
    """Agent info for permission display."""
    name: str
    status: str  # "running" or "stopped"
    type: str
    permitted: bool = False


# =========================================================================
# Shared Folder Models (Phase 9.11: Agent Shared Folders)
# =========================================================================

class SharedFolderConfig(BaseModel):
    """Configuration for an agent's shared folder settings."""
    agent_name: str
    expose_enabled: bool = False  # Whether this agent exposes a shared folder
    consume_enabled: bool = False  # Whether this agent mounts other agents' shared folders
    created_at: datetime
    updated_at: datetime


class SharedFolderConfigUpdate(BaseModel):
    """Request model for updating shared folder config."""
    expose_enabled: Optional[bool] = None
    consume_enabled: Optional[bool] = None


class SharedFolderMount(BaseModel):
    """A mounted shared folder from another agent."""
    source_agent: str  # The agent exposing the folder
    mount_path: str    # Where it's mounted in the consuming agent
    access_mode: str = "rw"  # "rw" or "ro": the mode the folder is given (§9.3 FR-1)
    currently_mounted: bool = False  # mounted in the running container, in any mode
    mode_differs: bool = False  # mounted with the other mode until the next start


class SharedFolderInfo(BaseModel):
    """Response model with full shared folder information."""
    agent_name: str
    expose_enabled: bool
    consume_enabled: bool
    exposed_volume: Optional[str] = None  # Volume name if exposing
    exposed_path: str = "/home/developer/shared-out"
    consumed_folders: List[SharedFolderMount] = []
    restart_required: bool = False  # True if config changed and restart needed


# =========================================================================
# System Settings Models
# =========================================================================

class SystemSetting(BaseModel):
    """A system-wide setting."""
    key: str
    value: str
    updated_at: datetime


class SystemSettingUpdate(BaseModel):
    """Request model for updating a system setting."""
    value: str


# =========================================================================
# Public Agent Link Models (Phase 12.2: Public Agent Links)
# =========================================================================

def _check_link_expiry(v: Optional[str]) -> Optional[str]:
    """Reject an `expires_at` that is not an ISO timestamp (#3583)."""
    if v:
        try:
            datetime.fromisoformat(v)
        except ValueError:
            raise ValueError("expires_at must be an ISO 8601 timestamp")
    return v


class PublicLinkCreate(BaseModel):
    """Request model for creating a public link.

    Email verification is driven by the agent-level access policy
    (`agent_ownership.require_email`, #311), not per-link.
    """
    name: Optional[str] = None  # Friendly name for the link
    expires_at: Optional[str] = None  # ISO timestamp for expiration
    link_type: str = "chat"  # currently only 'chat' is supported

    _expiry = field_validator("expires_at")(_check_link_expiry)


class PublicLinkUpdate(BaseModel):
    """Request model for updating a public link."""
    name: Optional[str] = None
    enabled: Optional[bool] = None
    expires_at: Optional[str] = None

    _expiry = field_validator("expires_at")(_check_link_expiry)


class PublicLink(BaseModel):
    """A public shareable link for an agent."""
    id: str
    agent_name: str
    token: str
    created_by: str  # User ID who created the link
    created_at: datetime
    expires_at: Optional[datetime] = None
    enabled: bool = True
    name: Optional[str] = None
    link_type: str = "chat"


class PublicLinkWithUrl(PublicLink):
    """Public link with generated URL."""
    url: str  # Internal URL (VPN/tailnet)
    external_url: Optional[str] = None  # External URL (public internet via Funnel/Tunnel)
    usage_stats: Optional[dict] = None


class PublicLinkInfo(BaseModel):
    """Public-facing link information (no sensitive data)."""
    valid: bool
    require_email: bool = False
    agent_available: bool = True
    reason: Optional[str] = None  # "expired", "disabled", "not_found"
    # Agent metadata (only populated when valid)
    agent_display_name: Optional[str] = None
    agent_description: Optional[str] = None
    is_autonomous: bool = False
    is_read_only: bool = False


class VerificationRequest(BaseModel):
    """Request to send a verification code."""
    token: str  # The public link token
    email: str  # Email to verify


class VerificationConfirm(BaseModel):
    """Request to confirm a verification code."""
    token: str  # The public link token
    email: str
    code: str  # 6-digit code


class VerificationResponse(BaseModel):
    """Response after verification confirmation."""
    verified: bool
    session_token: Optional[str] = None
    expires_at: Optional[str] = None
    error: Optional[str] = None


class WebFileUpload(BaseModel):
    """A file attachment sent via web chat (base64-encoded)."""
    name: str
    mimetype: str
    size: int
    data_base64: str  # raw base64 or data: URI from FileReader.readAsDataURL()


class PublicChatRequest(BaseModel):
    """Request to chat via a public link."""
    message: str
    session_token: Optional[str] = None  # Required if link requires email verification
    session_id: Optional[str] = None  # For anonymous links (stored in localStorage)
    async_mode: bool = False  # When true, return execution_id immediately for SSE streaming
    files: Optional[List[WebFileUpload]] = None  # File attachments (#364)


class PublicChatResponse(BaseModel):
    """Response from a public chat."""
    response: str
    session_id: Optional[str] = None  # Returned for anonymous links
    message_count: Optional[int] = None  # Number of messages in this session
    usage: Optional[dict] = None  # {"input_tokens": N, "output_tokens": N}


# =========================================================================
# Public Chat Session Models (Phase 12.2.5: Public Chat Persistence)
# =========================================================================

class PublicChatSession(BaseModel):
    """Persistent public chat session."""
    id: str
    link_id: str
    session_identifier: str  # email (for email links) or anonymous token
    identifier_type: str  # 'email' or 'anonymous'
    created_at: datetime
    last_message_at: datetime
    message_count: int = 0
    total_cost: float = 0.0


class PublicChatMessage(BaseModel):
    """A message in a public chat session."""
    id: str
    session_id: str
    role: str  # 'user' or 'assistant'
    content: str
    timestamp: datetime
    cost: Optional[float] = None
    # #903: per-message speaker attribution (thread-scoped channel sessions).
    sender_email: Optional[str] = None
    sender_label: Optional[str] = None
    # trinity#3402: set when the skill gate stopped this row's turn — never
    # replayed to the agent (`db/schema.py` documents the values).
    gate_hold: Optional[str] = None


# =========================================================================
# Email Authentication Models (Phase 12.4)
# =========================================================================

class EmailWhitelistEntry(BaseModel):
    """An email address in the whitelist."""
    id: int
    email: str
    added_by: str  # User ID
    added_by_username: Optional[str] = None
    added_at: datetime
    source: str  # "manual", "agent_sharing", "access_request", "cli"
    default_role: str = "user"  # Role assigned on first email login (#314)


# RFC 5321 §4.5.3.1.3: a forward-path is at most 256 octets including its angle
# brackets, so an address is at most 254.
WHITELIST_EMAIL_MAX_LENGTH = 254


class EmailWhitelistAdd(BaseModel):
    """Request to add an email to the whitelist."""
    email: str
    source: str = "manual"
    default_role: str = "user"  # Role assigned on first email login (#314)

    @field_validator("email")
    @classmethod
    def _normalize_email(cls, v: str) -> str:
        """Trim and lower-case the entry, and refuse what cannot be one address (#3455).

        The whitelist is matched by exact, lower-cased address
        (`db/email_auth.py::is_email_whitelisted`) — there is no domain or
        wildcard entry form — so a value that is not one address is a row that
        can never match a login. The route used to store whatever it was sent:
        `a@`, `@b.com`, and a 10 000-character string that stretched the
        Settings table to ~75 000px.

        The shape check is deliberately the minimal one `ScheduleCreate` uses
        (exactly one `@` with something on both sides, no whitespace, no control
        characters, bounded length): a self-hosted install whitelists intranet
        addresses (`user@localhost`) and internationalised ones, which a
        stricter grammar would refuse. Each refusal names its reason and never
        echoes the value — the reason is rendered beside the field, and an
        echoed 10 000 characters would reproduce the overflow there.
        """
        s = v.strip().lower()
        if not s:
            raise ValueError("email is required, for example user@example.com")
        if len(s) > WHITELIST_EMAIL_MAX_LENGTH:
            raise ValueError(
                f"email is too long ({len(s)} characters; "
                f"the limit is {WHITELIST_EMAIL_MAX_LENGTH})"
            )
        if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in s):
            raise ValueError(
                "email must not contain whitespace or control characters"
            )
        if s.count("@") != 1 or s.startswith("@") or s.endswith("@"):
            raise ValueError(
                "email must be a single address in the form name@domain, "
                "for example user@example.com"
            )
        return s


class EmailLoginRequest(BaseModel):
    """Request a login code via email."""
    # ent#1253: bounded before the per-address limiter is charged (RFC 5321 path limit).
    email: str = Field(max_length=254)


class EmailLoginVerify(BaseModel):
    """Verify a login code."""
    email: str
    code: str  # 6-digit code
    # trinity-enterprise#1107 ruling A: `"web"` from the SPA marks the session
    # interactive (the terms gate asks it); anything else, or absent, does not.
    client: Optional[str] = None


class EmailLoginHandoff(BaseModel):
    """#4157 — redeem a one-time Workspace sign-in hand-off at `/login`."""
    email: str
    token: str = Field(..., min_length=1, max_length=256)
    client: Optional[str] = None  # ent#1107 ruling A, as on EmailLoginVerify


class EmailLoginResponse(BaseModel):
    """Response after successful login."""
    access_token: str
    token_type: str = "bearer"
    user: dict  # User profile


# =========================================================================
# Agent Skills Models (Skills Management System)
# =========================================================================

class AgentSkill(BaseModel):
    """A skill assigned to an agent."""
    id: int
    agent_name: str
    skill_name: str
    assigned_by: str  # Username of who assigned
    assigned_at: datetime
    # ent#237: which source this assignment resolved from when it was made.
    # None = assigned before multi-source, or the source row is gone. Recorded
    # so a later cross-source swap under the same bare name is detectable.
    source_id: Optional[str] = None
    # #2914: the durable verdict of the last injection that looked at this
    # name. `conflict` = an agent-authored `.claude/skills/<name>/` blocks the
    # library package (the agent's own copy is what runs); None = no standing
    # conflict. Written and cleared by the inject path only.
    delivery_status: Optional[str] = None
    # ent#596 (Tandem R29): the agent that made the assignment, when the writer
    # was an agent principal; None for a human. `assigned_by` stays the owner's
    # username, so "the agent did it" is distinguishable from "the person did it".
    assigned_by_agent: Optional[str] = None
    # ent#530: False = present only because an assigned skill SET names it;
    # `via_sets` names those sets (filled by the router from the current catalogs).
    individual: bool = True
    via_sets: List[str] = []


class SkillSource(BaseModel):
    """One git repo the skills library syncs from (ent#237).

    Replaces the single ``skills_library_url`` system setting. Resolution on a
    name collision is ``priority`` ascending then ``created_at`` ascending —
    custom sources (100) beat the bundled default (1000), i.e. custom-wins.
    """
    id: str
    name: str
    url: str
    ref: str = "main"
    ref_type: str = "branch"   # 'branch' (tracks a moving head) | 'tag' (pinned)
    is_default: bool = False   # the bundled community source; at most one
    enabled: bool = True
    priority: int = 100
    last_sync_at: Optional[datetime] = None
    last_sync_status: Optional[str] = None   # 'success' | 'failed' | 'never'
    last_commit_sha: Optional[str] = None
    last_error: Optional[str] = None
    created_by: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    # trinity-enterprise#529: True while the seeded default still points where
    # the platform put it, so a newer bundled pin moves it at boot. The latest
    # move is recorded in the two fields after it (Settings → Library line).
    follows_bundled_pin: bool = False
    followed_from_ref: Optional[str] = None
    followed_at: Optional[datetime] = None


class SkillInfo(BaseModel):
    """Information about a skill from the library.

    ent#183: carries the parsed frontmatter contract (declared deps, env keys,
    automation level, invocability) plus package metadata. All additive with
    defaults so pre-contract consumers are unaffected.
    """
    name: str
    description: Optional[str] = None
    path: str  # Relative path in library
    content: Optional[str] = None  # Full SKILL.md content (optional)
    automation: Optional[str] = None  # e.g. autonomous | gated | manual (surfaced, not enforced)
    user_invocable: bool = True
    allowed_tools: Optional[Any] = None  # string or list, surfaced verbatim
    requires: Dict[str, List[str]] = Field(
        default_factory=lambda: {"packages": [], "binaries": [], "env": []}
    )
    multi_file: bool = False
    file_count: int = 0
    size_bytes: int = 0
    version: Optional[str] = None  # git tree SHA of the skill dir
    # ent#237 provenance. `source_name` carries no URL, so this model stays safe
    # for the non-admin per-agent Skills tab (source URLs are admin-only, on
    # GET /skills/sources).
    source_id: Optional[str] = None
    source_name: Optional[str] = None
    # Lower-precedence sources that also ship this name and are therefore
    # UNREACHABLE. Non-empty means the operator is running someone else's
    # version of this skill than a given source intended — AC#4 requires that be
    # visible, never a silent overwrite.
    shadowed_by: List[Dict[str, str]] = Field(default_factory=list)
    # trinity-enterprise#672 lifecycle. A deprecated skill stays listed and
    # assignable — flagged, never hidden. `superseded_by` is the library
    # author's text (one printable line, <= 200 chars), NOT a resolved skill
    # name, and is None unless `deprecated` is true.
    deprecated: bool = False
    superseded_by: Optional[str] = None
    # trinity-enterprise#753: `recommended` — the skill is gated by default on
    # every agent it is assigned to (the owner can clear it). None otherwise.
    approval: Optional[str] = None
    # trinity-enterprise#660: the author's `category:` (one line, <= 64 chars).
    # It narrows the Skills lists and nothing else reads it. URL-free, like
    # `source_name`.
    category: Optional[str] = None


class AgentSkillsUpdate(BaseModel):
    """Request model for bulk updating agent skills."""
    skills: List[str]  # List of skill names to assign
    # ent#530: the agent's skill SETS. None = leave sets untouched, so a client
    # that only knows skills can never drop a set; a list replaces the sets.
    # `set:<name>` entries in `skills` are accepted too and treated as sets.
    sets: Optional[List[str]] = None


class SkillsLibraryStatus(BaseModel):
    """Status of the skills library."""
    configured: bool
    url: Optional[str] = None
    branch: str = "main"
    last_sync: Optional[datetime] = None
    commit_sha: Optional[str] = None
    skill_count: int = 0


# =========================================================================
# Agent Tags Models (ORG-001: Agent Systems & Tags)
# =========================================================================

class AgentTagList(BaseModel):
    """Response model for agent tags."""
    agent_name: str
    tags: List[str]


class AgentTagsUpdate(BaseModel):
    """Request model for setting agent tags."""
    tags: List[str]


class TagWithCount(BaseModel):
    """Tag with agent count."""
    tag: str
    count: int


class AllTagsResponse(BaseModel):
    """Response model for listing all tags."""
    tags: List[TagWithCount]


# =========================================================================
# System Views Models (ORG-001 Phase 2: Agent Systems & Tags)
# =========================================================================

class SystemViewCreate(BaseModel):
    """Request model for creating a system view."""
    name: str
    description: Optional[str] = None
    icon: Optional[str] = None  # Emoji or icon identifier
    color: Optional[str] = None  # Hex color (e.g., "#8B5CF6")
    filter_tags: List[str]  # Tags to filter by (OR logic)
    is_shared: bool = False  # Visible to all users?


class SystemViewUpdate(BaseModel):
    """Request model for updating a system view."""
    name: Optional[str] = None
    description: Optional[str] = None
    icon: Optional[str] = None
    color: Optional[str] = None
    filter_tags: Optional[List[str]] = None
    is_shared: Optional[bool] = None


class SystemView(BaseModel):
    """A saved system view (filter for agents)."""
    id: str
    name: str
    description: Optional[str] = None
    icon: Optional[str] = None
    color: Optional[str] = None
    filter_tags: List[str]
    owner_id: str
    owner_email: Optional[str] = None
    is_shared: bool = False
    agent_count: int = 0  # Number of agents matching the filter
    created_at: str
    updated_at: str


class SystemViewList(BaseModel):
    """Response model for listing system views."""
    views: List[SystemView]


# =========================================================================
# Agent Notification Models (NOTIF-001)
# =========================================================================

class NotificationCreate(BaseModel):
    """Request model for creating a notification."""
    notification_type: str  # alert, info, status, completion, question
    title: str  # Required, max 200 chars
    message: Optional[str] = None
    priority: str = "normal"  # low, normal, high, urgent
    category: Optional[str] = None  # progress, anomaly, health, error, etc.
    metadata: Optional[dict] = None  # Any structured data


class Notification(BaseModel):
    """A notification from an agent."""
    id: str
    agent_name: str
    notification_type: str
    title: str
    message: Optional[str] = None
    priority: str = "normal"
    category: Optional[str] = None
    metadata: Optional[dict] = None
    status: str = "pending"  # pending, acknowledged, dismissed
    created_at: str
    acknowledged_at: Optional[str] = None
    acknowledged_by: Optional[str] = None


class NotificationList(BaseModel):
    """Response model for listing notifications."""
    count: int
    notifications: List[Notification]


class NotificationAcknowledge(BaseModel):
    """Response model for acknowledging a notification."""
    id: str
    status: str
    acknowledged_at: str
    acknowledged_by: str


# =========================================================================
# Subscription Credential Models (SUB-002: Long-Lived Subscription Tokens)
# =========================================================================

class SubscriptionCredentialCreate(BaseModel):
    """Request model for registering a subscription token from `claude setup-token`."""
    name: str  # Unique name for the subscription (e.g., "eugene-max")
    token: str  # Long-lived token from `claude setup-token` (sk-ant-oat01-...)
    subscription_type: Optional[str] = None  # "max", "pro", etc.
    rate_limit_tier: Optional[str] = None  # Rate limit tier if known

    @field_validator('token')
    @classmethod
    def validate_token_prefix(cls, v: str) -> str:
        if not v.startswith('sk-ant-oat01-'):
            raise ValueError("Token must start with 'sk-ant-oat01-' (from `claude setup-token`)")
        return v


class SubscriptionCredential(BaseModel):
    """A registered Claude subscription credential."""
    id: str
    name: str
    subscription_type: Optional[str] = None
    rate_limit_tier: Optional[str] = None
    owner_id: int
    owner_email: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    agent_count: int = 0  # Number of agents using this subscription


class SubscriptionWithAgents(SubscriptionCredential):
    """Subscription with list of assigned agents."""
    agents: List[str] = []


class AgentAuthStatus(BaseModel):
    """Auth status for an agent."""
    agent_name: str
    auth_mode: str  # "subscription", "managed", "api_key", "not_configured"
    subscription_name: Optional[str] = None
    subscription_id: Optional[str] = None
    has_api_key: bool = False


class SubscriptionUsageWindow(BaseModel):
    """Usage totals for a rolling time window. (SUB-004)"""
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    message_count: int = 0


class HeadroomWindow(BaseModel):
    """One rolling-limit window from the anthropic-ratelimit-unified-* headers (#471)."""
    utilization_pct: Optional[float] = None  # percent of the cap; past 100 on an overage plan (#2419)
    resets_at: Optional[str] = None          # ISO-Z
    status: Optional[str] = None             # provider's per-window status (e.g. "allowed")


class EnforcingWindow(BaseModel):
    """The window currently enforcing a rate limit (#4656).

    Present only when the provider reported at least one window; absent
    (None) when the provider gave no enforcing figure — never fabricated.
    `basis` names why this window was selected:
      "blocking_status"      — window status is not in the non-blocking set
      "representative_claim" — provider's own representative-claim header named it
      "highest_utilization"  — window with the highest utilization among non-blocking windows
    """
    window: str                              # key into the windows dict ("five_hour", "seven_day", ...)
    basis: str                               # "blocking_status" | "representative_claim" | "highest_utilization"
    utilization_pct: Optional[float] = None
    remaining_pct: Optional[float] = None   # max(0, 100 - utilization_pct); None when utilization absent
    resets_at: Optional[str] = None         # ISO-Z
    status: Optional[str] = None


class SubscriptionHeadroom(BaseModel):
    """Provider-truth headroom snapshot for one subscription (#471).

    Sourced from a minimal probe's response headers. Absent windows mean the
    provider did not report them — never fabricated.
    """
    five_hour: Optional[HeadroomWindow] = None
    seven_day: Optional[HeadroomWindow] = None
    windows: Dict[str, Any] = Field(default_factory=dict)  # all discovered windows (#4656)
    enforcing: Optional[EnforcingWindow] = None             # the binding window (#4656); null when absent
    representative_claim: Optional[str] = None  # which window binds ("five_hour"/"seven_day")
    overage_status: Optional[str] = None
    fetched_at: Optional[str] = None            # ISO-Z of the probe
    snapshot_age_seconds: Optional[int] = None
    status: str = "ok"                          # ok | invalid_token | rate_limited | error


class SubscriptionUsage(BaseModel):
    """Per-subscription usage across rolling time windows. (SUB-004; extended #471)

    #471 fields default so pre-#471 constructors and stored snapshots survive:
    `source` says where the *headroom* reading came from — "anthropic" (probe
    headers, `headroom` populated) or "observed" (DB-derived only). The
    windows/counters below are ALWAYS DB-derived and always populated (the
    load-bearing arm — see the #2170 lesson).
    """
    subscription_id: str
    window_5h: SubscriptionUsageWindow
    window_7d: SubscriptionUsageWindow
    agents: List[str] = []  # agents currently assigned to this subscription
    failure_events_24h: int = 0                 # #471: SUB-003 failure events on record (24h)
    failure_events_by_kind: Dict[str, int] = Field(default_factory=dict)  # {"rate_limit": n, "auth": n, "unknown": n}
    rate_limited_now: bool = False              # #471: ONE derivation (2h predicate OR fresh provider status)
    source: str = "observed"                    # #471: "anthropic" | "observed"
    headroom: Optional[SubscriptionHeadroom] = None  # #471: provider snapshot when available


class SubscriptionUsageBreakdownRow(BaseModel):
    """Per-agent consumption within one window (#471 Tier 2). Ranked by cost_usd
    desc at the query — cost is model-weighted by construction (API prices ≈
    limit-burn rates), the honest ranking on a mixed-model subscription."""
    agent_name: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    message_count: int = 0


class SubscriptionUsageBreakdown(BaseModel):
    """Per-agent breakdown for a subscription, both windows (#471 Tier 2)."""
    subscription_id: str
    window_5h: List[SubscriptionUsageBreakdownRow] = []
    window_7d: List[SubscriptionUsageBreakdownRow] = []


# =========================================================================
# Agent Monitoring Models (MON-001: Agent Health Monitoring)
# =========================================================================

class AgentHealthStatus(str, Enum):
    """Health status levels for agents."""
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"
    CRITICAL = "critical"
    UNKNOWN = "unknown"
    # #4891: the container was stopped on purpose (exited under a restart
    # policy that would have brought a crash back). Not an incident.
    STOPPED = "stopped"


class HealthCheckType(str, Enum):
    """Types of health checks."""
    DOCKER = "docker"
    NETWORK = "network"
    BUSINESS = "business"
    AGGREGATE = "aggregate"


class DockerHealthCheck(BaseModel):
    """Docker layer health check result."""
    agent_name: str
    container_status: Optional[str] = None  # running, stopped, paused, restarting
    exit_code: Optional[int] = None
    restart_count: int = 0
    oom_killed: bool = False
    # #4891: HostConfig.RestartPolicy.Name — tells a deliberate stop from a crash.
    restart_policy: Optional[str] = None
    # #4891: State.Error — set when Docker could not start the container (a
    # failed restart, a `created` container whose start failed). Never a stop.
    state_error: Optional[str] = None
    # #4891: a start/restart/recreate is in progress (agent_run_state marker),
    # so a non-running container is on its way back, not stopped.
    starting: bool = False
    cpu_percent: Optional[float] = None
    memory_percent: Optional[float] = None
    memory_mb: Optional[float] = None
    checked_at: str


class NetworkHealthCheck(BaseModel):
    """Network layer health check result."""
    agent_name: str
    reachable: bool
    status_code: Optional[int] = None
    latency_ms: Optional[float] = None
    error: Optional[str] = None
    checked_at: str


class BusinessHealthCheck(BaseModel):
    """Business logic health check result."""
    agent_name: str
    status: str = "healthy"  # healthy, degraded, unhealthy
    runtime_available: Optional[bool] = None
    claude_available: Optional[bool] = None
    context_percent: Optional[float] = None
    active_execution_count: int = 0
    stuck_execution_count: int = 0
    recent_error_rate: float = 0.0  # 0.0 - 1.0
    credential_status: Optional[str] = None  # null, "ok", "missing" (SUB-001/MON-001)
    # #1439: identity-clone status from /health ("ok"|"failed"). None when the
    # agent image predates #1439 (older images omit the key) — treated as healthy.
    clone_status: Optional[str] = None
    # trinity-enterprise#1387: OpenCode's container-start check from /health
    # ("ok"|"checking"|"not_run"|"stalled"|"failed"|"refused"). None on other
    # runtimes and older images, treated as healthy.
    runtime_start_check: Optional[str] = None
    # #1020: richer /health signal. None when the agent image predates #1020
    # (older agents omit these keys). `consecutive_failures` is the signal the
    # dispatch circuit breaker (#526) consumes; `last_task_at` powers liveness.
    consecutive_failures: Optional[int] = None
    last_task_at: Optional[str] = None
    checked_at: str


class AgentHealthDetail(BaseModel):
    """Detailed health information for a single agent."""
    agent_name: str
    aggregate_status: str
    last_check_at: Optional[str] = None
    # #3950: a stored reading older than this many seconds reads `unknown`.
    # #4893: null while monitoring is off (a reading then keeps its status).
    stale_after_seconds: Optional[int] = None
    # #4893: the saved monitoring setting, and while it is off one sentence
    # saying so and where an admin turns it on. None from a path that does not
    # set them (the scheduled probe's own result).
    monitoring_enabled: Optional[bool] = None
    monitoring_notice: Optional[str] = None
    # #4893: while monitoring is off, the stored reading's age (information,
    # not an issue). None while monitoring is on and on a fresh check.
    reading_note: Optional[str] = None
    docker: Optional[DockerHealthCheck] = None
    network: Optional[NetworkHealthCheck] = None
    business: Optional[BusinessHealthCheck] = None
    issues: List[str] = []
    recent_alerts: List[dict] = []
    uptime_percent_24h: Optional[float] = None
    avg_latency_24h_ms: Optional[float] = None
    # #4893: how many checks each 24h figure was computed from, over the same
    # rows. None from a path that computes neither figure.
    checks_24h: Optional[int] = None
    latency_samples_24h: Optional[int] = None
    # #526: unified breaker block — {dispatch:{...}, transport:{...}, open: bool,
    # config:{enabled}}. Same shape as GET /api/agents/{name}/circuit-breaker.
    circuit_breaker: Optional[dict] = None
    # ent#479: INFORMATIONAL declared-metric freshness — counts and names, no
    # values. It never feeds `aggregate_status` or `issues`: a business metric
    # going stale is the operator's news, not a platform health failure, and a
    # store read failure leaves this `None` rather than failing the check.
    metrics: Optional[dict] = None


class AgentSyncHealth(BaseModel):
    """One agent's git sync health on the fleet surfaces (trinity-enterprise#707).

    Read from `agent_sync_state` through the shared reader and the one policy
    (`services/sync_health_view.py`); the counts are None until the poller has
    observed the agent. `reason` never carries the agent-written git error.
    """
    binding: str  # "agent" | "deployment"
    auto_sync_enabled: bool = False
    ahead: Optional[int] = None  # origin on the agent's own branch (#2105)
    behind: Optional[int] = None
    dirty_files: Optional[int] = None
    last_successful_push_at: Optional[str] = None
    divergence_age_s: Optional[int] = None
    state: str  # green | yellow | red | unknown
    reason: str
    recommendation: Optional[str] = None
    frozen: bool = False


class FleetSyncSummary(BaseModel):
    """Fleet totals over the git-bound agents the caller can see (trinity-enterprise#707)."""
    git_bound: int = 0
    diverged: int = 0
    frozen: int = 0
    auto_sync_off: int = 0
    dirty: int = 0
    red: int = 0
    yellow: int = 0


class AgentHealthSummary(BaseModel):
    """Summary health info for fleet overview."""
    name: str
    status: str
    docker_status: Optional[str] = None
    network_reachable: Optional[bool] = None
    runtime_available: Optional[bool] = None
    last_check_at: Optional[str] = None
    issues: List[str] = []
    # #4893: while monitoring is off, how old this reading is and that nothing
    # refreshes it. Information, never an issue: it is not counted with
    # `issues`. None while monitoring is on.
    reading_note: Optional[str] = None
    # RELIABILITY-004 / #307: heartbeat liveness layer (additive — all default
    # None so old payloads and old-image agents stay non-breaking).
    # heartbeat_state ∈ {"alive","stale","unsupported"}; heartbeat_alive is
    # None for `unsupported` (an agent that never beat — never marked dead).
    heartbeat_alive: Optional[bool] = None
    last_heartbeat_age_s: Optional[float] = None
    heartbeat_active_executions: Optional[int] = None
    heartbeat_memory_mb: Optional[float] = None
    heartbeat_state: Optional[str] = None
    # trinity-enterprise#707: git sync health, an annotation like the heartbeat
    # layer — it never changes `status`. None = no git binding (or the sync
    # read degraded).
    sync: Optional[AgentSyncHealth] = None


class FleetHealthSummary(BaseModel):
    """Fleet-wide health summary."""
    total_agents: int = 0
    healthy: int = 0
    degraded: int = 0
    unhealthy: int = 0
    critical: int = 0
    unknown: int = 0
    stopped: int = 0  # #4891


class FleetHealthStatus(BaseModel):
    """Complete fleet health status response."""
    # #4893: the saved monitoring setting, not whether this worker's loop runs.
    enabled: bool = True
    # #4893: while monitoring is off, one sentence saying so and where an admin
    # turns it on; null while it is on.
    monitoring_notice: Optional[str] = None
    last_check_at: Optional[str] = None
    summary: FleetHealthSummary
    # #3950: a stored reading older than this many seconds reads `unknown`
    # (and is counted so); 3× the check interval. #4893: null while monitoring
    # is off.
    stale_after_seconds: Optional[int] = None
    agents: List[AgentHealthSummary] = []
    circuit_breakers: Optional[Dict[str, Any]] = None
    sync_summary: Optional[FleetSyncSummary] = None  # trinity-enterprise#707


class MonitoringConfig(BaseModel):
    """Monitoring service configuration.

    #1121: ``enabled`` is the single source of truth for whether fleet
    monitoring probes, and it defaults to **OFF** (new installs; an update
    keeps the saved row). #4893: every uvicorn worker starts a monitoring
    supervisor at boot whatever this flag says; each cycle the supervisor
    reads the saved ``monitoring_config`` and probes only while ``enabled``
    is set (and only the leader-lease holder does), so a change saved by
    any worker reaches every worker within one cycle and survives restarts.
    ``enable``/``disable``/``PUT /config`` save this flag.
    """
    enabled: bool = False

    # Check intervals (seconds)
    docker_check_interval: int = 30
    network_check_interval: int = 30
    business_check_interval: int = 60

    @field_validator(
        "docker_check_interval",
        "network_check_interval",
        "business_check_interval",
    )
    @classmethod
    def _intervals_must_be_positive(cls, v: int, info) -> int:
        # #1121: a non-positive interval makes ``asyncio.sleep`` return
        # immediately, turning the loop into a tight health-check flood.
        # Reject at construction (request body → 422; persisted bad config
        # → falls back to DEFAULT_CONFIG in the loader).
        if v < 1:
            raise ValueError(f"{info.field_name} must be >= 1 second")
        return v

    # Timeouts
    http_timeout: float = 10.0
    tcp_timeout: float = 5.0

    # Thresholds
    cpu_warning_percent: float = 80.0
    cpu_critical_percent: float = 95.0
    memory_warning_percent: float = 85.0
    memory_critical_percent: float = 95.0
    latency_warning_ms: float = 2000.0
    latency_critical_ms: float = 5000.0
    context_warning_percent: float = 85.0
    context_critical_percent: float = 95.0
    error_rate_warning: float = 0.3
    error_rate_critical: float = 0.5

    # Alert cooldowns (seconds)
    critical_cooldown: int = 300      # 5 min
    unhealthy_cooldown: int = 600     # 10 min
    degraded_cooldown: int = 1800     # 30 min

    # Stuck execution threshold (seconds)
    stuck_execution_threshold: int = 1800  # 30 min


class HealthCheckRecord(BaseModel):
    """Database record for a health check."""
    id: str
    agent_name: str
    check_type: str  # docker, network, business, aggregate
    status: str  # healthy, degraded, unhealthy, critical
    container_status: Optional[str] = None
    cpu_percent: Optional[float] = None
    memory_percent: Optional[float] = None
    memory_mb: Optional[float] = None
    restart_count: Optional[int] = None
    oom_killed: Optional[bool] = None
    reachable: Optional[bool] = None
    latency_ms: Optional[float] = None
    runtime_available: Optional[bool] = None
    claude_available: Optional[bool] = None
    context_percent: Optional[float] = None
    active_executions: Optional[int] = None
    error_rate: Optional[float] = None
    error_message: Optional[str] = None
    checked_at: str
    created_at: Optional[str] = None


# =========================================================================
# Slack Integration Models (SLACK-001)
# =========================================================================

class SlackConnectionCreate(BaseModel):
    """Request to create a Slack connection (internal, after OAuth)."""
    link_id: str
    slack_team_id: str
    slack_team_name: Optional[str] = None
    slack_bot_token: str
    connected_by: str


class SlackConnection(BaseModel):
    """A Slack workspace connection to a public link."""
    id: str
    link_id: str
    slack_team_id: str
    slack_team_name: Optional[str] = None
    connected_by: str
    connected_at: datetime
    enabled: bool = True


class SlackConnectionStatus(BaseModel):
    """Public status of a Slack connection (no token exposed)."""
    connected: bool
    team_id: Optional[str] = None
    team_name: Optional[str] = None
    connected_at: Optional[str] = None
    connected_by: Optional[str] = None
    enabled: bool = True


class SlackOAuthInitResponse(BaseModel):
    """Response when initiating Slack OAuth flow."""
    oauth_url: str


class SlackUserVerification(BaseModel):
    """A verified Slack user."""
    id: str
    link_id: str
    slack_user_id: str
    slack_team_id: str
    verified_email: str
    verification_method: str  # 'slack_profile' or 'email_code'
    verified_at: datetime


class SlackPendingVerification(BaseModel):
    """An in-progress Slack user verification."""
    id: str
    link_id: str
    slack_user_id: str
    slack_team_id: str
    email: Optional[str] = None
    code: Optional[str] = None
    created_at: datetime
    expires_at: datetime
    state: str = "awaiting_email"  # 'awaiting_email' or 'awaiting_code'


class SlackEvent(BaseModel):
    """Incoming Slack event wrapper."""
    type: str  # 'url_verification' or 'event_callback'
    challenge: Optional[str] = None  # For URL verification
    team_id: Optional[str] = None
    api_app_id: Optional[str] = None
    event: Optional[dict] = None
    event_id: Optional[str] = None
    event_time: Optional[int] = None


class SlackOAuthState(BaseModel):
    """Encrypted OAuth state passed through Slack."""
    link_id: str
    agent_name: str
    user_id: str
    timestamp: int


# =========================================================================
# Parallel Capacity Models (CAPACITY-001)
# =========================================================================

class CapacityUpdate(BaseModel):
    """Request model for updating agent parallel capacity."""
    max_parallel_tasks: int  # Must be 1..ceiling (#506; default ceiling 10)


class SlotInfo(BaseModel):
    """Information about a single execution slot."""
    slot_number: int
    execution_id: str
    started_at: str
    message_preview: str
    duration_seconds: int


class AgentCapacity(BaseModel):
    """Response model for agent capacity status.

    #506: ``max_parallel_tasks`` is the stored, editable per-agent value;
    ``ceiling`` is the fleet-wide admin cap; ``effective_max_parallel_tasks``
    is ``min(stored, ceiling)`` — the value the runtime actually admits against.
    ``available_slots`` is computed from the effective value so
    ``available_slots + active_slots == effective_max_parallel_tasks`` holds.
    """
    agent_name: str
    max_parallel_tasks: int
    ceiling: int
    effective_max_parallel_tasks: int
    active_slots: int
    available_slots: int
    slots: List[SlotInfo] = []


class BulkSlotState(BaseModel):
    """Response model for bulk slot state query (Dashboard)."""
    agents: dict  # {agent_name: {"max": N, "active": M}}
    timestamp: str
    # #526: per-agent dispatch-breaker state, ONLY for agents whose breaker is
    # non-closed (open). Empty when the global breaker is off or all closed.
    # {agent_name: {"state","failure_count","retry_after_seconds"}}
    circuit_breakers: dict = {}


# =========================================================================
# Nevermined Payment Models (NVM-001: x402 Payment Integration)
# =========================================================================

class NeverminedConfigCreate(BaseModel):
    """Request model for configuring Nevermined payments on an agent."""
    nvm_api_key: str  # Format: "env:jwt" e.g. "sandbox:eyJhbGci..."
    nvm_environment: str = "sandbox"  # sandbox, live, staging_sandbox, staging_live, custom
    nvm_agent_id: str  # Registered agent ID from Nevermined
    nvm_plan_id: str  # Registered plan ID from Nevermined
    credits_per_request: int = 1

    @field_validator('nvm_environment')
    @classmethod
    def validate_environment(cls, v: str) -> str:
        valid = {"sandbox", "live", "staging_sandbox", "staging_live", "custom"}
        if v not in valid:
            raise ValueError(f"nvm_environment must be one of: {', '.join(sorted(valid))}")
        return v

    @field_validator('credits_per_request')
    @classmethod
    def validate_credits(cls, v: int) -> int:
        # ent#679 T9: 0 is legal. A Nevermined *duration* plan charges by time,
        # not per call, so Trinity sends no amount to the facilitator and the
        # burn is whatever the plan defines; `credits_per_request` is display +
        # `credits_amount` logging only. The old `>= 1` floor made such a plan
        # impossible to configure honestly — the operator had to claim a
        # per-call credit price that nothing would ever charge. A NEGATIVE
        # amount is still a named 422: it is not a plan shape, it is a typo.
        if v < 0:
            raise ValueError("credits_per_request must be >= 0")
        return v


class NeverminedConfig(BaseModel):
    """Stored Nevermined configuration for an agent (no decrypted key)."""
    id: str
    agent_name: str
    nvm_environment: str
    nvm_agent_id: str
    nvm_plan_id: str
    credits_per_request: int
    enabled: bool
    created_at: str
    updated_at: str


class NeverminedPaymentResult(BaseModel):
    """Result from a verify or settle operation."""
    success: bool
    payer: Optional[str] = None
    agent_request_id: Optional[str] = None
    credits_redeemed: Optional[str] = None
    remaining_balance: Optional[str] = None
    tx_hash: Optional[str] = None
    error: Optional[str] = None
    #: Is this failure OURS rather than the token's (ent#679 E7)? A facilitator
    #: timeout, an SDK error or a saturated concurrency gate means we could not
    #: decide; a facilitator that answered "invalid" means the token is bad.
    #: Only the second should tell a caller to go buy a new one. Defaulted so a
    #: stored settle snapshot written before this field replays unchanged
    #: (`NeverminedPaymentResult(**snapshot)`), and deliberately NOT part of
    #: `_settle_snapshot` — it is about one attempt, not about the receipt.
    retryable: bool = False
    #: What a settle attempt left behind (#1408): settled / failed / not_charged
    #: / unknown / token_spent (`services/settle_outcome.py`). None on a verify
    #: result and on a snapshot stored before #1408, where `outcome_of` derives
    #: it from `success`.
    outcome: Optional[str] = None


class NeverminedPaymentLog(BaseModel):
    """A payment log entry."""
    id: str
    agent_name: str
    execution_id: Optional[str] = None
    action: str  # verify, settle, settle_failed, settle_unknown, reject
    subscriber_address: Optional[str] = None
    credits_amount: Optional[int] = None
    tx_hash: Optional[str] = None
    remaining_balance: Optional[int] = None
    success: bool
    error: Optional[str] = None
    created_at: str


# =========================================================================
# Agent Event Subscription Models (EVT-001: Agent Event Pub/Sub)
# =========================================================================

class EventSubscriptionCreate(BaseModel):
    """Request model for creating an event subscription."""
    source_agent: str  # Agent to subscribe to events from
    event_type: str  # Namespaced event type (e.g., "prediction.resolved")
    target_message: str  # Message template with {{payload.field}} placeholders
    enabled: bool = True


class EventSubscriptionUpdate(BaseModel):
    """Request model for updating an event subscription."""
    event_type: Optional[str] = None
    target_message: Optional[str] = None
    enabled: Optional[bool] = None


class EventSubscription(BaseModel):
    """A stored event subscription."""
    id: str
    subscriber_agent: str  # Agent that receives the event
    source_agent: str  # Agent that emits the event
    event_type: str  # Namespaced event type pattern
    target_message: str  # Message template
    enabled: bool = True
    created_at: str
    updated_at: str
    created_by: str
    # trinity#4986: why permissions refuse this subscription's deliveries —
    # "owner_has_no_access" (the subscriber's owner cannot open the source),
    # "no_permission" (the subscriber -> source permission is gone) or
    # "unreadable" (the permission could not be read) — or None when they do
    # not. Computed at read time by the function delivery asks, never stored.
    # Set only for a caller who may manage the subscriber; the routes drop an
    # unset field, so anyone else gets no such key.
    permission_block_reason: Optional[str] = None


class EventSubscriptionList(BaseModel):
    """Response model for listing event subscriptions."""
    count: int
    subscriptions: List[EventSubscription]


class AgentEvent(BaseModel):
    """A persisted agent event."""
    id: str
    source_agent: str
    event_type: str
    payload: Optional[dict] = None
    subscriptions_triggered: int = 0
    created_at: str


class AgentEventList(BaseModel):
    """Response model for listing agent events."""
    count: int
    events: List[AgentEvent]
