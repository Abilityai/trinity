"""
Pydantic models for the agent server.
"""
from pydantic import BaseModel, SecretStr
from typing import List, Optional, Dict, Any
from datetime import datetime


# ============================================================================
# Chat Models
# ============================================================================

class ChatMessage(BaseModel):
    role: str  # "user" or "assistant"
    content: str
    timestamp: datetime = None


class AuthOverride(BaseModel):
    """A credential for THIS ONE spawn (#3470 — SUB-003 walks the pool).

    Exactly one of the two is set. The backend sends it when it re-issues a
    refused turn on another credential: the agent applies it as the top env
    layer of that single `claude` subprocess and changes nothing in the
    container, so concurrent turns may run on different credentials and a
    plain `docker restart` cannot desynchronise anything. Claude Code only;
    other runtimes ignore it (they authenticate from their own `.env`).
    """
    # SecretStr: a `repr()` of the request, a validation error's echoed
    # `input`, or a stray `logger.info(f"{request}")` prints `**********`,
    # never the credential. Read with `.get_secret_value()`.
    oauth_token: Optional[SecretStr] = None  # CLAUDE_CODE_OAUTH_TOKEN for this spawn
    api_key: Optional[SecretStr] = None      # ANTHROPIC_API_KEY for this spawn

    @staticmethod
    def _value(secret: Optional[SecretStr]) -> Optional[str]:
        return secret.get_secret_value() if secret is not None else None

    def kind(self) -> Optional[str]:
        """``"oauth_token"`` / ``"api_key"`` / None when neither is usable."""
        token, key = self._value(self.oauth_token), self._value(self.api_key)
        if token and not key:
            return "oauth_token"
        if key and not token:
            return "api_key"
        return None

    def secret(self) -> Optional[str]:
        """The one usable credential's plaintext, or None."""
        kind = self.kind()
        if kind == "oauth_token":
            return self._value(self.oauth_token)
        if kind == "api_key":
            return self._value(self.api_key)
        return None


class ChatRequest(BaseModel):
    message: str
    stream: bool = False
    model: Optional[str] = None  # Model to use: sonnet, opus, haiku, or full model name
    system_prompt: Optional[str] = None  # Platform instructions (--append-system-prompt)
    execution_id: Optional[str] = None  # Database execution ID (enables termination tracking)
    # trinity-enterprise#752, #1837: the turn runs outside the agent's own
    # conversation and is NOT kept as it, so it never reads what the agent's
    # own conversation holds and the next own turn never resumes this one.
    # The platform sets it for every turn that does not serve the owner.
    isolated_session: bool = False
    # trinity-enterprise#1837: the conversation an isolated turn continues (a
    # person's own, kept by the platform). Read ONLY together with
    # `isolated_session`: an id on its own can never replace the agent's own
    # conversation. Claude Code and Gemini CLI; the others run the turn fresh.
    resume_session_id: Optional[str] = None
    # #3470: per-spawn credential for a SUB-003 re-issue. Ignored by old images.
    auth_override: Optional[AuthOverride] = None
    # #4156: the turn serves someone other than the owner — spawn with Claude
    # Code's shared auto-memory off. An older backend never sends it (False).
    disable_auto_memory: bool = False


class ChatResponse(BaseModel):
    """Enhanced chat response with execution log"""
    response: str
    execution_log: List["ExecutionLogEntry"] = []
    metadata: "ExecutionMetadata"
    timestamp: str


class ModelRequest(BaseModel):
    model: str  # Model alias: sonnet, opus, haiku, or full model name


# ============================================================================
# Credential Models
# ============================================================================

# ============================================================================
# Agent Info Models
# ============================================================================

class AgentInfo(BaseModel):
    name: str
    status: str
    claude_version: Optional[str] = None
    mcp_servers: List[str] = []
    uptime: Optional[str] = None


# ============================================================================
# Execution Log Models
# ============================================================================

class ExecutionLogEntry(BaseModel):
    """A single entry in the execution log (tool_use or tool_result)"""
    id: str
    type: str  # "tool_use" or "tool_result"
    tool: str
    input: Optional[Dict[str, Any]] = None
    output: Optional[str] = None  # Tool output for tool_result entries
    success: Optional[bool] = None
    duration_ms: Optional[int] = None
    timestamp: str


class CompactEvent(BaseModel):
    """One Claude Code auto-compact event observed in the stream-json output.

    Claude Code emits ``{"type":"system","subtype":"compact_boundary"}`` mid-turn
    when its conversation history reaches the CLI's compaction point (about 375K
    tokens on a 1M window since 2.1.334, ~85% of a 200K window). The compact
    summarizes that history into a ~10k summary in place. Capturing
    these events gives users honest signal about session state beyond the
    silent latency cost.
    """
    trigger: Optional[str] = None       # "auto" | "manual"
    pre_tokens: Optional[int] = None
    post_tokens: Optional[int] = None
    duration_ms: Optional[int] = None
    timestamp: Optional[str] = None


class ExecutionMetadata(BaseModel):
    """Metadata about the Claude Code execution"""
    cost_usd: Optional[float] = None
    duration_ms: Optional[int] = None
    num_turns: Optional[int] = None
    tool_count: int = 0
    session_id: Optional[str] = None
    execution_id: Optional[str] = None  # Unique ID for process registry (termination)
    # Token tracking for context window
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_tokens: int = 0
    cache_read_tokens: int = 0
    context_window: int = 200000  # Default max context
    error_type: Optional[str] = None  # Error classification from Claude Code (e.g., "rate_limit")
    error_message: Optional[str] = None  # Human-readable error message from Claude Code
    compact_events: List[CompactEvent] = []  # Auto-compact events observed mid-turn
    recovered_from_jsonl: bool = False  # Stdout race + JSONL fallback fired (response from disk, not stream)
    # #1870: a turn the runtime REPORTED AS FAILED (`error_during_execution`)
    # was recovered as a success because the transcript showed it completed.
    # Deliberately separate from `recovered_from_jsonl`, which #678 already
    # sets whenever mere *telemetry* is back-filled from disk — overloading it
    # would make "a reported failure became a success" unmeasurable, which is
    # precisely the thing that needs watching (a recovered answer can be a
    # mid-turn checkpoint rather than the final deliverable). Agent-side only:
    # additive, defaulted, rides the existing metadata.model_dump(); the
    # backend ignores unknown metadata keys, so old-backend/new-image is safe.
    recovered_terminal: bool = False
    # #2127: count of background tasks `claude --print` still had in flight when
    # it exited — i.e. it stopped waiting for work whose result was meant to be
    # part of this turn's output (its own wait ceiling, or a kill). 0 on every
    # healthy run, including a fan-out that drained normally. Additive: the
    # backend reads metadata as a plain dict, so nothing needs to know about it.
    # Consumption (a UI badge) rides with the ent#333 follow-up that surfaces
    # `recovered_terminal`; until then the response-text notice is the only
    # operator-visible channel, which is why the notice is not optional.
    background_tasks_pending_at_exit: int = 0
    model_name: Optional[str] = None  # Actual model id from assistant.message.model (e.g., "claude-sonnet-4-5") — #678
    # #1187: typed terminal-result seed (the #945 taxonomy). Populated by
    # newer runtimes (Codex) and currently UNUSED by the backend in the MVP —
    # the backend still infers AUTH from the HTTP status. A fast-follow makes
    # the backend read error_code directly and retire status-inference.
    status: Optional[str] = None  # "success" | "error"
    error_code: Optional[str] = None  # "AUTH" | "RATE_LIMIT" | "TIMEOUT" | "AGENT_ERROR" | "RUNTIME_UNAVAILABLE"
    # Abilityai/lilu#257 F6: how many times this turn was relaunched because
    # OpenCode produced ZERO bytes and never reached its first `step_start`.
    # 0 on every healthy turn and on every other runtime. It exists because
    # the stall is HOST-DEPENDENT (unreproduced on one container, ~13% per
    # attempt on another) — without it, an affected host looks merely "slow
    # but fine" in the ledger, since a retried turn that eventually succeeds
    # is recorded as a plain success. Additive: the backend reads metadata as
    # a plain dict, so an older backend simply ignores the key.
    stall_retries: int = 0
    # Abilityai/lilu#660: things the runtime could not honour on this turn
    # but did not fail it for — e.g. image attachments a provider cannot
    # receive. Empty on every healthy turn. Additive, like ``stall_retries``.
    warnings: List[str] = []


# ============================================================================
# Session Activity Models (for real-time monitoring)
# ============================================================================

class TimelineEntry(BaseModel):
    """A single entry in the session activity timeline"""
    id: str
    tool: str
    input: Optional[Dict[str, Any]] = None
    input_summary: str
    output_summary: Optional[str] = None
    duration_ms: Optional[int] = None
    started_at: str
    ended_at: Optional[str] = None
    success: Optional[bool] = None
    status: str  # "running" | "completed"


class ActiveTool(BaseModel):
    """Currently running tool"""
    name: str
    input_summary: str
    started_at: str


class SessionTotals(BaseModel):
    """Aggregate totals for the session"""
    calls: int = 0
    duration_ms: int = 0
    started_at: Optional[str] = None


class SessionActivity(BaseModel):
    """Session-wide activity tracking"""
    status: str = "idle"  # "running" | "idle"
    active_tool: Optional[ActiveTool] = None
    tool_counts: Dict[str, int] = {}
    timeline: List[TimelineEntry] = []
    totals: SessionTotals = SessionTotals()


class ToolCallDetail(BaseModel):
    """Full detail for a single tool call (for drill-down)"""
    id: str
    tool: str
    input: Optional[Dict[str, Any]] = None
    output: Optional[str] = None
    duration_ms: Optional[int] = None
    started_at: str
    ended_at: Optional[str] = None
    success: Optional[bool] = None


# ============================================================================
# Git Sync Models
# ============================================================================

class GitSyncRequest(BaseModel):
    """Request for git sync operation"""
    message: Optional[str] = None  # Custom commit message
    paths: Optional[List[str]] = None  # Specific paths to sync (default: all)
    strategy: Optional[str] = "normal"  # "normal", "pull_first", "force_push"


class GitPullRequest(BaseModel):
    """Request for git pull operation"""
    strategy: Optional[str] = "clean"  # "clean", "stash_reapply", "force_reset"


class GitCommitInfo(BaseModel):
    """Git commit information"""
    sha: str
    short_sha: str
    message: str
    author: str
    date: str


# ============================================================================
# File Browser Models
# ============================================================================

class FileInfo(BaseModel):
    """File or directory information"""
    name: str
    path: str
    type: str  # "file" or "directory"
    size: int
    modified: str


# ============================================================================
# Trinity Injection Models
# ============================================================================

class TrinityStatusResponse(BaseModel):
    """Response from Trinity status check"""
    injected: bool  # Always true — runtime injection via --append-system-prompt


# ============================================================================
# Parallel Task Execution Models (Headless Mode)
# ============================================================================

class ParallelTaskRequest(BaseModel):
    """Request for parallel task execution (stateless, no conversation context)"""
    message: str  # The task to execute
    model: Optional[str] = None  # Model override: sonnet, opus, haiku, or full model name
    allowed_tools: Optional[List[str]] = None  # Tool restrictions (--allowedTools)
    system_prompt: Optional[str] = None  # Additional instructions (--append-system-prompt)
    timeout_seconds: Optional[int] = 900  # Execution timeout (15 minutes default)
    max_turns: Optional[int] = None  # Maximum agentic turns (--max-turns) for runaway prevention
    execution_id: Optional[str] = None  # Database execution ID (used for process registry if provided)
    resume_session_id: Optional[str] = None  # Claude Code session ID for --resume (EXEC-023)
    persist_session: Optional[bool] = False  # Session tab: write the JSONL so future --resume works
    images: Optional[List[Dict[str, str]]] = None  # Vision images: [{"media_type": "image/jpeg", "data": "<base64>"}]
    # #1083 fire-and-forget: when true AND this agent runs the Claude runtime,
    # accept the turn with 202 and report the terminal via the backend's
    # result-callback endpoint. Ignored by non-Claude runtimes / old images
    # (they run synchronously and return 200 — the backend's non-202 fallback).
    async_result: Optional[bool] = False
    # #3470: per-spawn credential for a SUB-003 re-issue (see AuthOverride).
    auth_override: Optional[AuthOverride] = None
    # #4156: see ChatRequest.disable_auto_memory.
    disable_auto_memory: bool = False


class ParallelTaskResponse(BaseModel):
    """Response from parallel task execution"""
    response: str  # Claude's response
    execution_log: List[ExecutionLogEntry] = []  # Tool calls and results
    metadata: ExecutionMetadata  # Cost, tokens, duration
    session_id: str  # Unique session ID for this task
    timestamp: str  # ISO timestamp


# ============================================================================
# New Credential Models (CRED-002: Simplified Credential System)
# ============================================================================

class CredentialReadRequest(BaseModel):
    """Request to read credential files from workspace"""
    paths: List[str]  # List of file paths to read


class CredentialReadResponse(BaseModel):
    """Response with credential file contents"""
    files: Dict[str, str]  # {path: text content} for files that exist
    files_b64: Dict[str, str] = {}  # {path: base64} for non-UTF-8 (binary) files (#11)
    # Paths the agent proved absent (ent#1066). A requested path in none of the
    # three was not read — never "no file".
    missing: List[str] = []


class CredentialInjectRequest(BaseModel):
    """Request to inject credential files into workspace"""
    files: Dict[str, str] = {}      # {path: text content} to write
    files_b64: Dict[str, str] = {}  # {path: base64(content)} for binary creds (#11)


class CredentialInjectResponse(BaseModel):
    """Response from credential injection"""
    status: str  # "success"
    files_written: List[str]


class CredentialListItem(BaseModel):
    """One discovered credential file (#11 — drives export-captures-all)."""
    path: str
    size: int
    binary: bool


class CredentialListResponse(BaseModel):
    files: List[CredentialListItem]


class TokenReloadRequest(BaseModel):
    """Request to hot-reload the subscription OAuth token (#1089).

    Surgical alternative to a container recreate: mutates the agent-server
    process env so the NEXT claude subprocess uses the rotated token while
    in-flight turns keep their already-inherited old token and finish.
    """
    token: str  # CLAUDE_CODE_OAUTH_TOKEN value to apply
    remove_api_key: bool = False  # also drop ANTHROPIC_API_KEY from env


class TokenReloadResponse(BaseModel):
    """Response from a subscription token hot-reload"""
    status: str  # "success"
    reloaded: bool
    # #2114: NAMES (never values) of force-unset keys present in the current
    # .env parse — i.e. keys that would shadow subscription auth at spawn were
    # they not suppressed. The backend logs a WARNING when non-empty, so the
    # shadow is diagnosed from the backend log at switch time.
    env_shadow: List[str] = []
