"""
Pydantic models for the Trinity backend API.
"""
import json
import math
import os
import re
import unicodedata

from pydantic import BaseModel, ConfigDict, Discriminator, EmailStr, Field, PrivateAttr, SecretStr, StrictBool, StrictInt, Tag, field_validator, model_validator
from typing import Annotated, Any, Dict, List, Literal, Optional, Union
from datetime import datetime
from enum import Enum

from utils.helpers import parse_iso_timestamp, to_utc_iso
from utils.addressee import normalize_addressee_email
from utils.role_id import parse_role_id
from db_models import WebFileUpload  # noqa: F401 — re-exported for router imports
from db_models import SubscriptionCredential
from db_models import AgentShare


# Fork-to-own destination: "owner/name". Owner per GitHub rules (alphanumeric +
# inner hyphens); repo name word chars, dots, hyphens. Anchored so the value can
# be safely embedded in GitHub API paths and git URLs (trinity-enterprise#93).
_FORK_DESTINATION_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?/[A-Za-z0-9._-]+$"
)


# A GitHub PAT is sent as an `Authorization: Bearer <pat>` header
# (`services/github_service.py`) and embedded in a git remote URL. h11 rejects an
# illegal header value by ECHOING it, so a token carrying `\r` or `\n` — what a
# paste from a terminal or clipboard routinely picks up — surfaces the RAW token
# in the exception message, which then reaches an error response and the platform
# log (Vector-captured, operator-readable). Validating the charset HERE closes
# that at the boundary, once, for every consumer — rather than scrubbing each
# error handler downstream and hoping none is missed.
#
# `\x21-\x7E` is printable ASCII minus space: a superset of every GitHub PAT
# format (classic `ghp_*` and fine-grained `github_pat_*` are `[A-Za-z0-9_]`) and
# exactly the set that is safe in both a header value and a URL userinfo field.
# Deliberately permissive about WHICH printable characters, so a future token
# format is not rejected; strict about whitespace and control characters, which
# is where the leak lives.
_PAT_SAFE_RE = re.compile(r"^[\x21-\x7E]+$")


def _validate_pat_secret(v: SecretStr) -> SecretStr:
    """Strip surrounding whitespace and reject a header-unsafe GitHub token."""
    raw = v.get_secret_value().strip()
    if (refusal := github_pat_charset_error(raw)):
        raise ValueError(refusal)
    return SecretStr(raw)


def github_pat_charset_error(value: str) -> Optional[str]:
    """The refusal message for ``value`` as a GitHub token, or None when it
    passes: for a route that answers a refusal in its own shape (ent#1149).
    Each message is fixed text, chosen here rather than read off an exception,
    and never echoes the value — that is the leak this guard exists to prevent."""
    raw = value.strip()
    if not raw:
        return "github_pat must not be empty"
    if not _PAT_SAFE_RE.match(raw):
        return (
            "github_pat contains characters that are not valid in a GitHub "
            "token (whitespace, line breaks or control characters). Copy the "
            "token again without surrounding whitespace."
        )
    return None


class ForkToOwnRequest(BaseModel):
    """Fork-to-own creation parameters (trinity-enterprise#93).

    Copies the GitHub template into a repo the user owns before creating the
    agent from it. The PAT is the USER's token — it creates the destination
    repo, pushes the template copy, and becomes the agent's per-agent PAT
    (#347). SecretStr keeps it out of reprs/logs; unwrap exactly once at the
    crud boundary.
    """
    destination_repo: str = Field(
        ..., description="Destination repo as owner/name in the user's account or org"
    )
    github_pat: Optional[SecretStr] = Field(
        None,
        description=(
            "User's GitHub PAT — creates the repo and becomes the agent's git identity. "
            "Omit to use the creator's saved personal token (#3164); the platform "
            "token is never used for a fork"
        ),
    )
    private: bool = Field(
        True, description="Destination repo visibility (private by default)"
    )

    @field_validator("destination_repo")
    @classmethod
    def _validate_destination(cls, v: str) -> str:
        v = v.strip()
        if ".." in v or not _FORK_DESTINATION_RE.match(v):
            raise ValueError(
                "destination_repo must be 'owner/name' (GitHub owner and repo "
                "name characters only)"
            )
        return v

    @field_validator("github_pat")
    @classmethod
    def _validate_pat(cls, v: Optional[SecretStr]) -> Optional[SecretStr]:
        return None if v is None else _validate_pat_secret(v)


class BindAgentRepoRequest(BaseModel):
    """Post-creation repo binding parameters (trinity-enterprise#109).

    Points a LIVE agent at a GitHub repo the user owns, creating it if needed,
    from the agent's *current workspace* — not from its template. Same three
    fields as :class:`ForkToOwnRequest` and the same destination validator, but
    a distinct model because the two are distinct API contracts (a create-time
    sub-object vs a standalone request body) and #654/Invariant #14 wants the
    contract visible here rather than aliased.

    ``github_pat`` is the USER's token: it creates/validates the destination,
    authenticates the in-container push, and is then persisted as the agent's
    per-agent PAT (#347). SecretStr keeps it out of reprs/logs; unwrap exactly
    once at the service boundary.
    """

    destination_repo: str = Field(
        ...,
        description="Destination repo as owner/name in the user's account or org",
    )
    github_pat: Optional[SecretStr] = Field(
        None,
        description=(
            "User's GitHub PAT — creates/authorizes the repo and becomes the "
            "agent's git identity. Omit to use the caller's saved personal token "
            "(#3164); the platform token is never used"
        ),
    )
    private: bool = Field(
        True, description="Destination repo visibility (private by default)"
    )

    @field_validator("destination_repo")
    @classmethod
    def _validate_destination(cls, v: str) -> str:
        v = v.strip()
        if ".." in v or not _FORK_DESTINATION_RE.match(v):
            raise ValueError(
                "destination_repo must be 'owner/name' (GitHub owner and repo "
                "name characters only)"
            )
        return v

    @field_validator("github_pat")
    @classmethod
    def _validate_pat(cls, v: Optional[SecretStr]) -> Optional[SecretStr]:
        return None if v is None else _validate_pat_secret(v)


class BindAgentRepoResponse(BaseModel):
    """Result of a successful post-creation repo binding (trinity-enterprise#109).

    Carries no token and no repo URL containing one. ``previous_repo`` is
    echoed so the UI can state what the agent moved *from* without a second
    round-trip, and ``recreated`` tells the operator whether the container env
    was actually re-baked — the step that makes the rebind survive a restart.
    """

    success: bool = True
    agent_name: str
    github_repo: str
    previous_repo: str
    default_branch: str
    private: bool
    created_repo: bool
    reused_existing: bool
    recreated: bool
    repo_url: str
    message: str


class EphemeralConfig(BaseModel):
    """Ephemeral "ghost" agent budget (trinity-enterprise#69).

    At least one of ``max_executions`` / ``ttl_seconds`` is required. A TTL is
    ALWAYS stamped at creation (defaulting to the platform ceiling when only
    ``max_executions`` is given) so no ghost is immortal.
    """
    max_executions: Optional[int] = Field(
        None, ge=1, le=100,
        description="Discard after this many terminal executions (1-100)",
    )
    ttl_seconds: Optional[int] = Field(
        None, ge=60,
        description="Discard after this many seconds (60..platform ceiling, default ceiling 24h)",
    )

    @model_validator(mode="after")
    def _at_least_one_budget(self):
        if self.max_executions is None and self.ttl_seconds is None:
            raise ValueError(
                "ephemeral requires max_executions and/or ttl_seconds"
            )
        return self


class AgentConfig(BaseModel):
    """Configuration for creating a new agent."""
    name: str  # the immutable slug — every route/container/volume/key keys on it
    # ent#1640: optional human-facing display label set AT creation. Presentation
    # only; None → the agent renders under its slug (exactly today's behavior).
    # Same normalization + named validation as the post-creation PUT /label.
    display_label: Optional[str] = None
    # #2104: the free-text agent `type` taxonomy is retired — tags are the
    # classification mechanism. A `type=` kwarg from an older caller is
    # silently ignored (Pydantic default extra="ignore"), never an error.
    base_image: str = "trinity-agent-base:latest"
    resources: Optional[dict] = {"cpu": "2", "memory": "4g"}
    tools: Optional[List[str]] = ["filesystem", "web_search"]
    mcp_servers: Optional[List[str]] = []
    custom_instructions: Optional[str] = None
    port: Optional[int] = None  # SSH port (auto-assigned if None)
    template: Optional[str] = None  # Template to initialize agent from
    # GitHub-native agent support
    github_repo: Optional[str] = None  # GitHub repo (e.g., "Abilityai/agent-ruby")
    github_credential_id: Optional[str] = None  # Credential ID for GitHub PAT
    # GitHub source mode (unidirectional pull from a branch)
    source_branch: Optional[str] = "main"  # Branch to pull updates from
    source_mode: Optional[bool] = True  # True = track source branch (pull only), False = create working branch
    # trinity-enterprise#705: what is being created. "agent" (the default when
    # None) is an agent whose repository IS the agent — a working branch it alone
    # writes, auto-sync on, freeze-on-failure on — granted only when the repo is
    # the creator's own (not a catalog template; owner == the token's GitHub
    # login) and the creator's own token (never the platform-wide one) can
    # actually push to it; otherwise it stays pull-only. "deployment" is a
    # deployment of a codebase: source mode, no auto-push. An EXPLICIT
    # `source_mode` always wins for the MODE; an auto-pushing agent (explicit
    # working branch and fork-to-own included) also gets freeze-on-failure.
    kind: Optional[Literal["agent", "deployment"]] = None
    # Multi-runtime support
    # Unset = the template's `runtime:` block, else the instance default, else
    # Claude Code (`services/runtime_catalog.py`, trinity-enterprise#1383).
    runtime: Optional[str] = None  # "claude-code" | "opencode" | "codex" | "gemini-cli"
    runtime_model: Optional[str] = None  # Model override (e.g., "sonnet-4.5", "gemini-2.5-pro")
    # A managed model source (trinity-enterprise#1597): read only by a registered
    # provider's `prepare_create`; with none registered they change nothing.
    model_source: Optional[str] = Field(default=None, max_length=64)
    model_tier: Optional[str] = Field(default=None, max_length=64)
    # Set by the create path when the template itself declared the runtime; a
    # private attribute, so no request can claim it.
    _runtime_from_template: bool = PrivateAttr(default=False)
    # Security options
    full_capabilities: Optional[bool] = False  # True = Docker default caps (apt-get works), False = restricted (secure default)
    # Fork-to-own creation (trinity-enterprise#93): copy the github: template
    # into a user-owned repo first; the agent is created from that copy.
    fork_to_own: Optional[ForkToOwnRequest] = None
    # trinity-enterprise#15: explicit GitHub import intent. None → legacy
    # behavior (clone semantics; fork when a fork_to_own block is present).
    # "copy" is a backend-materialized snapshot: no git sync, no git-config
    # row, no GitHub env in the container.
    import_intent: Optional[Literal["fork", "copy", "clone"]] = None
    # Ephemeral "ghost" agent (trinity-enterprise#69): budgeted, volume-less,
    # hard-discarded at budget. Entitlement-gated at the creation path.
    ephemeral: Optional[EphemeralConfig] = None
    # trinity-enterprise#1512: run limits to create the agent with (a manifest
    # member's `run_limits:`, or the caller's). Field by field over the
    # template's own `run_limits:`; None → the template's, else the default.
    run_limits: Optional[Dict[str, int]] = None

    @field_validator("display_label")
    @classmethod
    def _normalize_display_label(cls, v: Optional[str]) -> Optional[str]:
        return normalize_display_label(v)

    @field_validator("run_limits", mode="before")
    @classmethod
    def _validate_run_limits(cls, v):
        from utils import run_limits
        return run_limits.parse(v, "Agent")


# ent#181/#1640 — the human-facing display label. Shared normalization + a
# NAMED validation error (not a generic 422 blob), used everywhere a label is
# accepted (set-after-creation AND at creation), so the policy lives in one place.
DISPLAY_LABEL_MAX_LEN = 120


def normalize_display_label(value: Optional[str]) -> Optional[str]:
    """Trim, empty→None (clear), reject control chars / line breaks, cap length.

    Uniqueness is deliberately NOT enforced — the slug (`agent_name`) already
    guarantees uniqueness; a display label is a presentation string that may
    legitimately repeat across agents (#1640). Raises ``ValueError`` with a
    specific message on bad input so callers surface a named error.
    """
    if value is None:
        return None
    # Normalize to NFC so visually-identical labels compare/store consistently.
    value = unicodedata.normalize("NFC", value).strip()
    if not value:
        return None  # blank clears the label → render under the slug again
    if len(value) > DISPLAY_LABEL_MAX_LEN:
        raise ValueError(
            f"display label must be at most {DISPLAY_LABEL_MAX_LEN} characters"
        )
    # A display name is a single line: reject control chars (category Cc, incl.
    # \n\t\r) and the Unicode line/paragraph separators.
    if any(unicodedata.category(ch) == "Cc" or ch in (" ", " ") for ch in value):
        raise ValueError("display label must not contain control characters or line breaks")
    return value


class AgentLabelUpdate(BaseModel):
    """PUT body — set or clear an agent's human-facing label (ent#181).

    `label=None` (or blank) clears it, and the agent renders under its slug
    again. Presentation only: the slug never moves, which is the entire point —
    a slug rename re-keys ~20 tables and strands the agent's volumes (#1664).

    #1821: `label` is REQUIRED-but-nullable, and unknown fields are rejected.
    Clearing is a legitimate operation expressed as an explicit null, but with
    an ignored-extras model and a `None` default it was also what you got from
    any body the server did not recognise — so `{"display_label": "..."}` (an
    easy mistake: `display_label` is the DB column and `display_name` the
    response field) returned 200 and silently wiped the label. Both an unknown
    field and an empty `{}` now 422 instead of destroying data.
    """
    model_config = ConfigDict(extra="forbid")

    label: Optional[str]

    @field_validator("label")
    @classmethod
    def _normalize_label(cls, v: Optional[str]) -> Optional[str]:
        return normalize_display_label(v)


class AgentStatus(BaseModel):
    """Status of an agent container. (#2104: no `type` — the taxonomy is retired.)"""
    name: str
    status: str
    port: int  # SSH port only - UI no longer exposed externally
    created: datetime
    resources: dict
    container_id: Optional[str] = None
    template: Optional[str] = None
    runtime: Optional[str] = "claude-code"  # "claude-code" or "gemini-cli"
    base_image_version: Optional[str] = None  # Version of trinity-agent-base image
    ephemeral: Optional[bool] = False  # trinity-enterprise#69: ghost agent (budgeted, hard-discarded)
    display_label: Optional[str] = None  # ent#181: human-facing name; None = render `name` (the slug)
    # #3872: a persisted git config exists (the repo is bound) — set by the
    # detail endpoint only; the header reserves its GitHub row on it at first
    # paint. None = not resolved (the list path never reads it).
    git_configured: Optional[bool] = None
    # trinity-enterprise#15: copy-intent provenance — {source_repo, source_branch,
    # head_sha, file_count}; set only on the create response of a snapshot import.
    import_snapshot: Optional[Dict[str, Any]] = None
    # trinity-enterprise#705: on a `github:` create, how the git mode was decided
    # — {kind, source_mode, pushes, reason} — so "why is this agent pull-only?" has an
    # answer. `pushes` (ent#704) is whether it auto-pushes; fork-to-own is
    # source_mode AND pushes, so the UI must never infer it from source_mode.
    git_mode: Optional[dict] = None
    # trinity-enterprise#1512: on a create, each declared turn limit raised to
    # the platform default — [{field, declared, applied}] (operator ruling
    # 2026-12-05: a declaration never sets one below it). Create response only.
    run_limits_raised: Optional[List[Dict[str, Any]]] = None
    # trinity-enterprise#1007: the create-time kind, read from the `trinity.kind`
    # label. None = unknown (created before the label, rebuilt by
    # recreate_missing_container, or the system agent) — never a default.
    kind: Optional[Literal["agent", "deployment"]] = None
    # #5118: the container was rebuilt with nothing on record saying which
    # runtime it had, so `runtime` is a guess. Read from its label, so it holds
    # however the agent was started.
    runtime_assumed: bool = False

    class Config:
        json_encoders = {
            # Use to_utc_iso to ensure 'Z' suffix for frontend compatibility
            datetime: lambda v: to_utc_iso(v) if v else None
        }


class AgentCreateStatus(AgentStatus):
    """#4890: the create answer of a call that carried `custom_instructions`.
    A separate model so that no other AgentStatus payload (a create without
    instructions, the agent list) gains the key, even as null."""
    # Whether the instructions were written into CLAUDE.md — {written, reason,
    # detail}. `written` false means nothing was written; `detail` says why.
    custom_instructions_delivery: Dict[str, Any]


class AgentSubscriptionPressure(BaseModel):
    """One agent's subscription-pressure row for the Dashboard batch endpoint
    (#471). `auth_mode` reuses the `AgentAuthStatus` vocabulary verbatim
    ("subscription" | "api_key" | "not_configured") — never a third enum.
    An explicit response_model allow-list (ent#334): the payload is
    disclosure-bearing (subscription names to shared accessors, matching the
    per-agent `AgentAuthStatus` gate), so nothing extra may ride along."""
    agent_name: str
    auth_mode: str
    subscription_name: Optional[str] = None
    failure_events_24h: int = 0
    # #2352: the auth-kind slice of the total above. `failure_events_24h` cannot
    # tell a 429 from a rejected token, and since the display predicate was
    # narrowed to real 429s, a dead-token subscription is no longer
    # `rate_limited_now` — without this field the badge would just swap one
    # wrong word for another.
    auth_failures_24h: int = 0
    rate_limited_now: bool = False
    # #2352: the provider probe's own verdict — "ok" | "invalid_token" |
    # "rate_limited" | "error", or None when no snapshot exists at all. A
    # rejected token is the most actionable state this payload can carry and is
    # otherwise indistinguishable from "no provider data".
    token_status: Optional[str] = None
    utilization_5h_pct: Optional[float] = None  # provider-truth when fresh, else None
    headroom_source: str = "observed"           # "anthropic" | "observed"


class SubscriptionPressureResponse(BaseModel):
    """Batch payload for `GET /api/agents/subscription-pressure` (#471)."""
    agents: List[AgentSubscriptionPressure] = []


class HeadroomHistoryWindow(BaseModel):
    """One rolling-limit window inside a history bucket (ent#433).

    `utilization_pct` is nullable INDEPENDENTLY of `status`: a 429 reports
    `status='rate_limited'` with no figure. A consumer must render that as an
    outage, never as 0% — coercing the NULL inverts the single most important
    sample in the series.
    """
    utilization_pct: Optional[float] = None
    resets_at: Optional[str] = None
    status: Optional[str] = None


class HeadroomHistoryBucket(BaseModel):
    """The LAST probe in one time bucket (ent#433).

    `last`, not `max`: probes are demand-driven, so a max is biased by how often
    anyone looked; the 5h and 7d windows peak at different instants so a
    two-column max has no single owning row; and a max over `utilization_pct`
    silently drops rate-limited samples that carry no figure.

    BOTH timestamps are load-bearing and neither substitutes for the other:
    `bucket_start` is the logical slot (what makes a gap detectable — a real
    timestamp alone cannot distinguish sample jitter from a missing bucket), and
    `fetched_at` is when the provider was actually asked. Buckets with no sample
    are simply absent; consumers render gaps as gaps and never interpolate.
    """
    bucket_start: str
    fetched_at: str
    status: str
    samples: int = 0
    five_hour: HeadroomHistoryWindow = Field(default_factory=HeadroomHistoryWindow)
    seven_day: HeadroomHistoryWindow = Field(default_factory=HeadroomHistoryWindow)
    representative_claim: Optional[str] = None
    overage_status: Optional[str] = None
    unified_status: Optional[str] = None


class SubscriptionHeadroomHistory(BaseModel):
    """Windowed headroom series for one subscription (ent#433).

    `coverage_pct` states how much of the window was actually observed
    (buckets holding a sample ÷ buckets elapsed). It exists so a thin series
    REPORTS ITSELF as thin rather than rendering as a confident flat line —
    the structural form of the honest-gaps rule, and the reason a sparse chart
    must never become an argument for probing more often.
    """
    subscription_id: str
    window: str          # "24h" | "7d" | "30d"
    bucket: str          # "hour" | "day"
    buckets: List[HeadroomHistoryBucket] = []
    coverage_pct: float = 0.0


class AgentHealthBucket(BaseModel):
    """One UTC clock-hour of an agent's network checks (#4686).

    `checks` counts checks that measured reachability and `reachable` those
    that found the agent. `latency_samples` is how many carried a latency (a
    failed check carries none), and `avg_latency_ms` their mean — a coarser
    roll-up weights latency by `latency_samples`, never by `checks`.
    """
    bucket_start: str
    checks: int = 0
    reachable: int = 0
    latency_samples: int = 0
    avg_latency_ms: Optional[float] = None


class AgentHealthBuckets(BaseModel):
    """An agent's reachability and latency over `[window_start, window_end]` (#4686).

    Dense and oldest first: every clock-hour the window touches, `hours + 1`
    buckets with a partial first and last. An hour with no checks is
    `checks: 0` and renders as "no checks recorded", never as down: monitoring
    may have been off, and hours older than the install's health-check
    retention are empty too.
    """
    agent_name: str
    check_type: str = "network"
    hours: int
    bucket_seconds: int = 3600
    window_start: str
    window_end: str
    checks: int = 0
    buckets: List[AgentHealthBucket] = []


class User(BaseModel):
    """Authenticated user."""
    id: int
    username: str
    email: Optional[str] = None
    role: str = "user"
    # For agent-scoped MCP API keys, this is the agent name
    agent_name: Optional[str] = None
    # For connector-scoped MCP keys, the single agent this key may consume.
    # Set ⇒ the principal is consumption-only: it may read/chat ONLY this agent
    # and may NOT perform owner or role-gated operations, even though it
    # resolves to the owner user. Edition-agnostic enforcement primitive — the
    # key itself is minted by an entitled module (core-primitive + enterprise-
    # knob, same shape as users.suspended_at #995).
    connector_agent: Optional[str] = None
    # ent#163: True for a `portal_delegate` MCP key — a trusted issuer that may
    # exchange an asserted end-user email for a portal session, and NOTHING else
    # (fenced centrally in `dependencies.get_current_user`). Like every MCP key
    # it resolves to the key OWNER, so a consumer must branch on this flag
    # rather than on the resolved user: the whole point of the request is that
    # it concerns somebody other than the owner.
    portal_delegate: bool = False
    # #1854: the raw `mcp_api_keys.scope` this principal authenticated with, or
    # None on the JWT (interactive human) branch. `scope` is a free-text column
    # with NO CHECK constraint and already carries five live values
    # (user/agent/system/connector/portal_delegate), so the two flags above are a
    # DENYlist over an open space: `scope='system'` sets neither `agent_name`
    # (only for scope='agent') nor `connector_agent` (only for
    # scope='connector'), walks through both guards, and resolves to the key
    # OWNER carrying the owner's role. This field is what lets a guard be an
    # ALLOWlist ("is this a human?") instead — fail-closed against a sixth scope
    # a future PR invents. Also the missing audit dimension: without it a
    # credential-rotation row cannot distinguish "the owner from a browser" from
    # "the owner's leaked MCP key".
    mcp_scope: Optional[str] = None
    # #2323: WHICH credential this principal presented. `validate_mcp_api_key`
    # has always returned these; `get_current_user` dropped them, so an admin
    # action taken with a machine key audited byte-identically to the owner in a
    # browser — and `routers/a2a.py` read `mcp_key_id` off this model via
    # `getattr` in two places that have therefore never worked (one of them the
    # A2A idempotency SCOPE, where the fallback to username collapses two
    # agent-scoped keys of one owner into a shared `messageId` namespace).
    # None on the JWT branch, which is the honest "no credential" answer.
    mcp_key_id: Optional[str] = None
    mcp_key_name: Optional[str] = None
    # ent#614: the source agent the BACKEND vouches for. Set only on an EVT-001
    # loopback JWT (`scope == dependencies.EVENT_LOOPBACK_SCOPE`, minted by
    # `event_dispatch_service._get_internal_token`), and only when the event
    # was agent-originated — `emit_event` writes a JWT caller's USERNAME into
    # `agent_events.source_agent`, and that must never be certified as an agent.
    # `dependencies.resolve_source_agent` treats it as the principal's identity,
    # exactly like `agent_name` for an agent-scoped key, so the loopback's
    # `X-Source-Agent` header is honoured for this one value and nothing else.
    # None on every other branch, JWT humans included.
    vouched_source_agent: Optional[str] = None
    # #2973: the inter-agent chain depth (#2806) the backend computed when it
    # dispatched an EVT-001 event, carried as a signed loopback claim so the
    # subscriber's execution inherits it instead of starting a new root. Set
    # only on a loopback JWT; None on every other branch.
    loopback_chain_depth: Optional[int] = None
    # trinity-enterprise#751: True only on the EVT-001 loopback JWT. That token
    # resolves to `sub: "admin"` with no `mcp_scope` and no agent identity — the
    # exact shape of a signed-in human — so without this flag a subscription an
    # agent created could reach `/task` looking like the admin in a browser.
    # `dependencies.is_person_principal` refuses it.
    is_event_loopback: bool = False
    # trinity-enterprise#1107 (ruling A): True only on a JWT carrying the
    # `interactive` claim — the session the SPA declared at sign-in
    # (`client=web` on `/api/token`, `"client": "web"` on the email verify).
    # The terms gate asks exactly these sessions; a token without the claim
    # (the CLI, curl, a harness, a session minted before the claim existed) is
    # never asked. A UX/record contract the client declares, not a security
    # boundary — nothing is authorized by it. False on every other branch.
    interactive_session: bool = False
    # trinity-enterprise#629 + #164: the agents a capability fence admitted an
    # agent key to on THIS request (`dependencies._admit_capability_reach`).
    # Private, so it is never serialized and never set from a token: the only
    # writer is `enforce_agent_capability`, after the grant check and the owner bound.
    # One principal object per request (FastAPI caches `get_current_user`), so
    # it cannot outlive the request that earned it.
    _capability_reach: set = PrivateAttr(default_factory=set)
    # trinity-enterprise#926: the raw `X-Trinity-Execution-Id` an AGENT-scoped
    # key's request carried (#2392) — the turn the agent is acting in. Private
    # like the reach set: written only by `dependencies.record_acting_turn`, from
    # the request, never from a token, and never serialized. Read by the viewer
    # helpers, which narrow a shared person's turn to that person's rows.
    _acting_execution_id: Optional[str] = PrivateAttr(default=None)
    # The turn_tier_service answer for it, computed once per request.
    _acting_turn_cache: Optional[tuple] = PrivateAttr(default=None)
    # trinity-enterprise#872: `dependencies.principal_reach`'s per-request memo of
    # an agent key's fleet reach. Private, never serialized; None until read.
    _fleet_reach: Optional[set] = PrivateAttr(default=None)
    # trinity-enterprise#1024: the agent an ADMIN's user-scoped MCP key acts on
    # behalf of, admitted from `X-Trinity-Act-As-Agent` by
    # `dependencies.admit_act_as` and by nothing else. Private and never
    # serialized, like the turn above; read through `act_as_agent_of`.
    _act_as_agent: Optional[str] = PrivateAttr(default=None)
    # trinity-enterprise#1623: the seated person a schedule this agent key
    # creates is recorded as. Written only by
    # `dependencies._enforce_standing_work_fence`, read through
    # `dependencies.seat_turn_schedule_person`; never serialized.
    _seat_turn_person: Optional[int] = PrivateAttr(default=None)


class Token(BaseModel):
    """OAuth2 password-grant response for ``POST /token``.

    Two mutually exclusive shapes, and the routes serialize with
    ``response_model_exclude_none=True`` so each carries **only** its own
    fields (#2322):

    * **Grant issued** — ``access_token`` + ``token_type``. The 2FA fields are
      absent, which is what makes this docstring's old claim ("absent in
      OSS-only builds") true; before #2322 every successful login, OSS
      included, carried all four of them as ``null``.
    * **Second factor pending** (enterprise 2FA, #5) — ``mfa_required`` +
      ``challenge_token`` (+ the two flags), and **no** ``access_token`` and
      **no** ``token_type``. The caller completes the flow at
      ``/api/enterprise/2fa/login/*`` to obtain the real token.

    ``token_type`` is the load-bearing part of that second bullet and the
    reason it is ``Optional`` rather than a plain ``str`` default. A password
    grant that did not issue a session must not describe itself as a bearer
    grant: it made a refusal indistinguishable from a success for every
    client that reads the token field without checking it (our own MCP client
    and CLI both did), turning a login refusal into unexplained 401s much
    later. Both success paths set it explicitly, so the wire format of a real
    grant is unchanged.
    """
    access_token: Optional[str] = None
    token_type: Optional[str] = None
    mfa_required: Optional[bool] = None
    mfa_enrolled: Optional[bool] = None
    enrollment_required: Optional[bool] = None
    challenge_token: Optional[str] = None


class ChatMessageRequest(BaseModel):
    """Request model for chat messages."""
    message: str
    model: Optional[str] = None  # Model alias: sonnet, opus, haiku, or full model name
    # ent#1105: an edition may attribute this execution to a project. Checked
    # before the row exists; refused 422 project_attribution_unavailable in OSS.
    project_id: Optional[str] = Field(None, min_length=1, max_length=64)
    # #4538: the caller's own word on its wake, read only for an agent's call.
    # `wake: false` declines the turn started on the caller when this run ends;
    # `true` or absent keep the default (it never forces a wake the owner
    # switched off). `caller_wait_ms` is how long the caller waits for the
    # reply: a run that ends inside it was answered inline and wakes nobody.
    wake: Optional[bool] = None
    caller_wait_ms: Optional[int] = Field(None, ge=1, le=86_400_000)


class ReportBackRequest(BaseModel):
    """#3295: ask that a sequential ``/chat`` execution report its terminal into
    the caller's conversation. Sent by the MCP server when a sequential call
    ends in a receipt instead of the reply, naming the CALLER's own turn; the
    row inherits that turn's channel context through the same provenance
    guard a ``/task`` child uses (``_inherited_channel_context``)."""
    model_config = ConfigDict(extra="forbid")
    parent_execution_id: str = Field(min_length=1, max_length=128)


class ModelChangeRequest(BaseModel):
    """Request model for changing agent's model."""
    model: str  # Model alias: sonnet, opus, haiku, or full model name


class ParallelTaskRequest(BaseModel):
    """Request model for parallel task execution (stateless, no conversation context)."""
    message: str  # The task to execute (may include context prompt with history)
    model: Optional[str] = None  # Model override: sonnet, opus, haiku, or full model name
    allowed_tools: Optional[List[str]] = None  # Tool restrictions (--allowedTools)
    system_prompt: Optional[str] = None  # Additional instructions (--append-system-prompt)
    timeout_seconds: Optional[int] = None  # DEPRECATED (#1068, demotion PR 1): per-task override. Agent execution_timeout_seconds (#665) / schedule cap (#913) is authoritative; honored-but-clamped to the agent cap for now, to be removed after one release of soak. None = use agent's config.
    # Maximum agentic turns (--max-turns) for runaway prevention. #2328: bounded to the
    # owner guardrail's own legal range (routers/agent_config.py
    # `_GUARDRAILS_NUMBER_BOUNDS["max_turns_task"]`, parity-tested), so 0, a negative
    # or an unbounded value is a 422 here whatever image the agent runs; the /task
    # route then clamps it to the owner's configured `max_turns_task`.
    max_turns: Optional[int] = Field(None, ge=1, le=500)
    async_mode: Optional[bool] = False  # If true, return immediately with execution_id (fire-and-forget)
    save_to_session: Optional[bool] = False  # If true, persist messages to chat_sessions (for authenticated Chat tab)
    user_message: Optional[str] = None  # Original user message (without context), used when save_to_session=True
    create_new_session: Optional[bool] = False  # If true, close existing active sessions and create a new one
    chat_session_id: Optional[str] = None  # Explicit chat session ID to save messages to (for continuing existing sessions)
    resume_session_id: Optional[str] = None  # Claude Code session ID to resume (EXEC-023)
    inject_result: Optional[bool] = False  # If true and self-task, inject result as message in originating chat session (SELF-EXEC-001)
    files: Optional[List[WebFileUpload]] = None  # File attachments (#364)
    # ent#224: the CALLER's current execution id. When agent A delegates to B,
    # B inherits A's originating channel/thread from this row, so B's completion
    # can be reported back to the Slack thread the work actually came from.
    # Optional and fail-open — absent means "no channel context to inherit".
    parent_execution_id: Optional[str] = None
    # ent#1105: an edition may attribute this execution to a project. Checked
    # before the row exists; refused 422 project_attribution_unavailable in OSS.
    project_id: Optional[str] = Field(None, min_length=1, max_length=64)
    # #4538: as on ChatMessageRequest. `wake: false` works on a sync and an
    # async call; `caller_wait_ms` is read on a sync call only (an async call
    # answers with a receipt, never inline).
    wake: Optional[bool] = None
    caller_wait_ms: Optional[int] = Field(None, ge=1, le=86_400_000)


# ============================================================================
# Activity Stream Models
# ============================================================================

class ActivityType(str, Enum):
    """Types of activities that can be tracked."""
    # Chat activities
    CHAT_START = "chat_start"
    CHAT_END = "chat_end"
    TOOL_CALL = "tool_call"

    # Schedule activities
    SCHEDULE_START = "schedule_start"
    SCHEDULE_END = "schedule_end"

    # Collaboration activities
    AGENT_COLLABORATION = "agent_collaboration"

    # Self-execute activities (agent runs background task on itself during chat)
    SELF_TASK = "self_task"

    # Execution control activities
    EXECUTION_CANCELLED = "execution_cancelled"

    # Future activity types (not yet implemented)
    FILE_ACCESS = "file_access"
    MODEL_CHANGE = "model_change"
    CREDENTIAL_RELOAD = "credential_reload"
    GIT_SYNC = "git_sync"


class ActivityState(str, Enum):
    """State of an activity."""
    STARTED = "started"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"  # #1332: user-cancelled terminal, distinct from FAILED


class ActivityCreate(BaseModel):
    """Request model for creating a new activity."""
    agent_name: str
    activity_type: ActivityType
    activity_state: ActivityState = ActivityState.STARTED
    parent_activity_id: Optional[str] = None
    user_id: Optional[int] = None
    triggered_by: str = "user"  # user, schedule, agent, system
    related_chat_message_id: Optional[str] = None
    related_execution_id: Optional[str] = None
    details: Optional[Dict] = None
    error: Optional[str] = None


class Activity(BaseModel):
    """Activity record from database."""
    id: str
    agent_name: str
    activity_type: str
    activity_state: str
    parent_activity_id: Optional[str] = None
    started_at: str
    completed_at: Optional[str] = None
    duration_ms: Optional[int] = None
    user_id: Optional[int] = None
    triggered_by: str
    related_chat_message_id: Optional[str] = None
    related_execution_id: Optional[str] = None
    details: Optional[Dict] = None
    error: Optional[str] = None
    created_at: str

    class Config:
        from_attributes = True


# ============================================================================
# Agent Reports (#918) — agent-published structured telemetry / domain reports
# ============================================================================

# Max serialized-JSON byte length of a report payload. Enforced at the router
# (oversize → HTTP 413) to bound SQLite growth and list-response weight.
# #1537: raised from 256 KiB. Measured on a live fleet before choosing: the
# reports in existence were 201 bytes on average, 683 at the largest — four
# orders of magnitude under the old cap. So the cap was never the thing agents
# hit; it was the thing that would reject the FIRST real tabular report (a lead
# list, a scan result) the moment one appeared. 5 MiB is a deliberate middle:
# comfortably past "thousands of rows" of ordinary tabular JSON, and still small
# enough that one row is a sane thing to hold in memory while rendering.
#
# The blob stays in one TEXT column. Off-row storage was considered and NOT
# built: with no payload anywhere near the old cap, a migration + a rows table
# would be a schema commitment made against a hypothetical. The paginated row
# reader below is what keeps a large payload off the wire; if real payloads ever
# approach this ceiling, THAT measurement is what should justify moving them
# off-row.
REPORT_PAYLOAD_MAX_BYTES = 5 * 1024 * 1024  # 5 MiB

# Rows returned per page by the tabular row reader (#1537). Bounds the response
# even when a payload carries tens of thousands of rows.
REPORT_ROWS_PAGE_DEFAULT = 100
REPORT_ROWS_PAGE_MAX = 1000

# Renderer hints the frontend understands; an unknown/absent hint falls back to
# the report_type prefix map, then the JSON viewer.
ReportDisplayHint = Literal["table", "kpi", "markdown", "timeline", "json"]

_REPORT_TYPE_RE = re.compile(r"^[a-z0-9_]+(\.[a-z0-9_]+)+$")


def _validate_iso8601(value: Optional[str]) -> Optional[str]:
    """Reject a non-ISO-8601 period bound (None passes through)."""
    if value is None:
        return value
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        raise ValueError("must be an ISO-8601 timestamp")
    return value


# ---------------------------------------------------------------------------
# Agent canvas (ent#438)
# ---------------------------------------------------------------------------

# A canvas id lands in a URL and is half a primary key, so it is
# charset-validated the way #919's pipeline ids are, not merely length-capped.
CANVAS_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

# Serialized blocks ceiling. An order of magnitude under the report cap by
# intent: a report is an archive that may legitimately carry a large table,
# whereas a canvas is a surface re-sent in full on every update and re-read on
# every page load.
CANVAS_BLOCKS_MAX_BYTES = 512 * 1024  # 512 KiB
CANVAS_MAX_BLOCKS = 50

# ent#553 — the bound on the number of canvases ONE agent may hold.
#
# `agent_canvases` is bounded per canvas by its composite key (a write replaces
# the row), but `canvas_id` is agent-chosen, so an agent writing one canvas per
# run grows the table without limit. ent#438 read the first fact and concluded
# the table needed no retention; the unbounded axis was missed, not decided.
#
# A CAP rather than a retention window, by operator ruling 2026-09-08: a window
# deletes a person's surfaces on a timer, which is the failure direction #1638
# established, whereas a cap refuses a WRITE and never destroys anything. The
# refusal is named and tells the agent to retire a canvas (`clear_canvas`).
# Generous on purpose — it is a runaway guard, not a budget anyone should feel.
CANVAS_MAX_PER_AGENT = int(os.getenv("CANVAS_MAX_PER_AGENT", "100"))

# ent#553 — how many canvases one bulk delete may name. A separate constant
# from the per-agent cap: this bounds ONE request's `IN (...)` clause, that
# bounds the table.
CANVAS_BULK_DELETE_MAX = 100

CANVAS_RATE_LIMIT = int(os.getenv("CANVAS_RATE_LIMIT", "60"))
CANVAS_RATE_WINDOW = int(os.getenv("CANVAS_RATE_WINDOW", "60"))

# ent#536 — the ONE default canvas an agent and its voice mode both write to.
# Named canvases remain for everything else; this is the id the MCP tools and
# the voice panel tools fall back to, so both writers land on the same surface.
DEFAULT_CANVAS_ID = "main"

# Per-kind ceilings (ent#536), stated to the agent in the MCP description and the
# platform prompt. The 512 KiB block cap alone is too loose for two inputs whose
# cost is not proportional to their size: an inline image is bytes the browser
# must decode on every read, and Mermaid parse time is superlinear on hostile
# source.
CANVAS_IMAGE_INLINE_MAX_BYTES = 64 * 1024   # data: URI length cap
CANVAS_IMAGE_SRC_MAX_CHARS = 2048           # any other image src
CANVAS_DIAGRAM_MAX_CHARS = 20_000           # Mermaid source

# A block id shares the canvas id charset: it is addressed by `patch_canvas`
# and lands in a named error, so it carries the same guard.
CANVAS_BLOCK_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

# ent#537 — starter layouts. A canvas may declare ONE template by name; each
# names the slots its blocks may fill. A layout never hides a block: an
# unslotted block, or one naming a slot the layout does not know, renders
# after the layout — so an unknown SLOT is not refused (losing content to a
# typo is the worse failure), while an unknown TEMPLATE is (there is nothing
# to fall back to but stacked, and silently stacking teaches the wrong name).
# Keep in step with `CANVAS_TEMPLATES` in `canvas.ts` and `LAYOUTS` in the
# frontend `canvasLayouts.js`; `test_ent537_canvas_design_kit.py` pins them.
CANVAS_LAYOUT_SLOTS: Dict[str, List[str]] = {
    "dashboard": ["header", "kpis", "main", "side", "footer"],
    "report": ["header", "summary", "body", "figures", "appendix"],
    "brief": ["header", "key-points", "body"],
    "status-board": ["header", "status", "issues", "next", "log"],
}
CANVAS_TEMPLATES = tuple(CANVAS_LAYOUT_SLOTS)
CanvasTemplate = Literal["dashboard", "report", "brief", "status-board"]
# A slot name is a short lowercase token: it lands in a CSS grid-area name.
CANVAS_SLOT_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")

# Block kinds. The first five delegate to the shared `components/reports/`
# dispatch — reused, never forked, because those renderer keys are CI-pinned as
# the canonical contract (`test_1535_report_prompt_guidance.py`). `chart`,
# `html`, `image` and `diagram` are the canvas's own (ent#438, widened by
# ent#536); the report `display_hint` enum is deliberately NOT widened, because
# a canvas is a superset of a report's rendering rather than a change to what a
# report is.
CanvasBlockKind = Literal[
    "table", "kpi", "markdown", "timeline", "json", "chart", "html", "image", "diagram",
]

# `operator` (default) is fail-closed: a canvas reaches a Workspace client only
# because the agent explicitly said `roster`.
CanvasAudience = Literal["operator", "roster"]


class CanvasBlock(BaseModel):
    """One rendered block on a canvas (ent#438)."""
    kind: CanvasBlockKind
    # Optional on a full write — `set_canvas` assigns `b1..bN` to id-less
    # blocks so every stored block is addressable by `patch_canvas` (ent#536).
    id: Optional[str] = Field(None, pattern=CANVAS_BLOCK_ID_RE.pattern)
    title: Optional[str] = Field(None, max_length=300)
    # ent#537 — which slot of the canvas's `template` this block fills. A
    # rendering hint that travels with the block (so `patch_canvas` keeps it),
    # never a capability — which is why it may live inside the block while
    # `audience` may not.
    slot: Optional[str] = Field(None, pattern=CANVAS_SLOT_RE.pattern)
    # Free-form per kind, byte-capped as a whole at the router. A dict OR a
    # list, because `table` rows and `kpi` tiles are naturally arrays and
    # forcing a wrapper object on the agent buys nothing.
    payload: Union[Dict, List] = Field(default_factory=dict)


class CanvasPatchBlock(CanvasBlock):
    """A block in a `patch_canvas` write — the id is what names the target (ent#536)."""
    id: str = Field(..., pattern=CANVAS_BLOCK_ID_RE.pattern)


class CanvasPatch(BaseModel):
    """Request body for replacing only the named blocks of a canvas (ent#536).

    Order is kept and unknown ids are refused by name: the agent says what
    changes, and the surface never silently gains or loses a block (the #438
    rule that there is no append — restated for a partial write).
    """
    model_config = ConfigDict(extra="forbid")

    blocks: List[CanvasPatchBlock] = Field(..., min_length=1, max_length=CANVAS_MAX_BLOCKS)
    execution_id: Optional[str] = Field(None, max_length=128)


class CanvasWrite(BaseModel):
    """Request body for an agent writing its canvas (ent#438).

    The agent is resolved server-side from the auth context, never from this
    body, and `audience` is a validated field rather than a key inside a block
    — `blocks` is agent-authored free-form content, so an audience buried there
    would let a prompt-injected agent choose who reads it (the ent#364 rule).
    """
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = Field(None, max_length=300)
    blocks: List[CanvasBlock] = Field(default_factory=list, max_length=CANVAS_MAX_BLOCKS)
    audience: CanvasAudience = "operator"
    # ent#537 — a starter layout by name; None keeps the stacked default.
    template: Optional[CanvasTemplate] = None
    # The turn this write came from. Validated against the agent
    # (`resolve_and_validate_execution`, the MEM-001 rule) — provenance, and
    # what makes the derived staleness claim checkable.
    execution_id: Optional[str] = Field(None, max_length=128)


class CanvasSummary(BaseModel):
    """List-response model — metadata only, never carries ``blocks`` (ent#438)."""
    agent_name: str
    canvas_id: str
    title: Optional[str] = None
    audience: str
    schema_version: Optional[int] = 1
    created_at: str
    updated_at: str
    updated_by_execution_id: Optional[str] = None
    # ent#537 — the starter layout, or None for stacked blocks.
    template: Optional[str] = None
    # Derived, never stored: the agent has run since this canvas was written.
    # Computed but NOT rendered since #2734 — kept so the derivation stays
    # recoverable, and still counting the writing run as a run "since".
    stale: bool = False
    # ent#553 — a human's pin. Stored, unlike `stale`, and never agent-written.
    pinned: bool = False
    # Derived, never stored. A `Field(description=...)` and not a bare comment
    # on purpose: a comment is invisible to `model_fields`, so nothing can
    # assert it, and it never reaches the OpenAPI schema the MCP consumer reads.
    agent_last_run_at: Optional[str] = Field(
        default=None,
        description=(
            "When the agent last FINISHED a run (db.last_completed_execution_at). "
            "Null both when it never has and when that read failed — the header "
            "omits the fact rather than asserting either, because 'we could not "
            "read it' must never render as 'it never ran'."
        ),
    )


class Canvas(CanvasSummary):
    """Detail-response model — summary plus the blocks (ent#438)."""
    blocks: List[Dict] = Field(default_factory=list)


class CanvasWriteResult(Canvas):
    """Write-response model — the canvas, plus whether the writer can be seen (#2577).

    A SUBCLASS rather than a wrapper: the MCP tool echoes this object back as
    `canvas`, and nesting it under a new key would change that shape for every
    existing caller to no benefit. `list`/`get` keep the narrower `Canvas` —
    they answer about a canvas, not about a requester, so a verdict there would
    be a claim with no session to make it about.

    Both fields are three-state, and default to "no claim". Widening a canvas to
    `roster` publishes it to everyone the agent is shared with, so a wrong
    `False` costs an over-share — "could not tell" must stay distinguishable
    from "no" (#2196). A write with no resolvable `execution_id` therefore
    answers `None` and says nothing.
    """
    #: True / False when the writing session's reader is known, else None.
    visible_to_requester: Optional[bool] = None
    #: Present only when there is something actionable to say.
    visibility_note: Optional[str] = None


class CanvasPinRequest(BaseModel):
    """Pin or unpin one canvas (ent#553).

    `pinned` is required-but-explicit rather than a toggle: a toggle round-trips
    the client's stale idea of the current state, so two people pinning at once
    get whichever order the requests landed in. Stating the target value makes
    the write idempotent and the intent readable in the audit row.
    """
    model_config = ConfigDict(extra="forbid")

    pinned: bool


class CanvasShareCreate(BaseModel):
    """Mint a share link for one canvas (ent#554).

    `scope` defaults to the NARROW one. Sharing must never widen the ent#438
    audience by accident, so reaching further than "the people who could
    already see it" is an explicit value a caller has to type.
    """
    model_config = ConfigDict(extra="forbid")

    scope: Literal["authorized", "public"] = "authorized"
    expires_at: Optional[str] = Field(None, max_length=64)


class CanvasShare(BaseModel):
    """A share link as its owner sees it."""
    id: str
    agent_name: str
    canvas_id: str
    token: str
    scope: str
    url: Optional[str] = None
    created_at: str
    expires_at: Optional[str] = None
    revoked_at: Optional[str] = None
    last_viewed_at: Optional[str] = None
    view_count: int = 0


class CanvasBulkDelete(BaseModel):
    """Remove several canvases in one action (ent#553).

    Bounded because the ids land in one `IN (...)` clause, and named explicitly
    rather than reusing the block cap — these count different things.
    """
    model_config = ConfigDict(extra="forbid")

    canvas_ids: List[str] = Field(..., min_length=1, max_length=CANVAS_BULK_DELETE_MAX)


class CanvasBulkDeleteResult(BaseModel):
    """What a bulk delete actually removed (ent#553).

    `deleted` is the ids that existed, not the ids that were asked for, so the
    UI can say "3 of 5 removed" honestly — and `requested` keeps the caller's
    count visible beside it rather than making the client remember what it sent.
    """
    agent_name: str
    requested: int
    deleted: List[str]


_AUDIENCE_EMAIL_ERROR = "audience_email must be an email address"


def _validate_audience_email(v: Optional[str]) -> Optional[str]:
    """The boundary form of the one addressee rule (#2955).

    The validator raises exactly where the resolver answers `None` for a
    non-blank input — one shape rule (`utils/addressee.py`), two callers
    (`ReportCreate`, `ShareFileMcpRequest`). Blank is "absent", never an
    error: "unaddressed" has exactly one spelling, so the audience column
    never holds ''. The message names the field, which is why this wrapper
    lives in the contract module and not in the leaf.
    """
    if v is None or not str(v).strip():
        return None
    email = normalize_addressee_email(v)
    if email is None:
        raise ValueError(_AUDIENCE_EMAIL_ERROR)
    return email


def _role_address(v: Optional[str], words: tuple) -> Optional[str]:
    """One of ``words``, or a canon role id ``role:<id>`` lower-cased
    (trinity-enterprise#1853)."""
    if v is None or v in words:
        return v
    role_id = parse_role_id(v)
    if role_id is None:
        raise ValueError(f"must be one of {', '.join(words)}, or role:<id>")
    return f"role:{role_id}"


class ReportCreate(BaseModel):
    """Request body for an agent publishing a structured report (#918).

    The agent + author are resolved server-side from the MCP/JWT auth context —
    never from this body — so a report cannot be attributed to another agent.
    """
    report_type: str = Field(..., min_length=1, max_length=128)
    title: str = Field(..., min_length=1, max_length=300)
    payload: Dict  # byte-capped at the router (REPORT_PAYLOAD_MAX_BYTES → 413)
    display_hint: Optional[ReportDisplayHint] = None
    schema_version: int = Field(1, ge=1, le=1000)
    period_start: Optional[str] = None
    period_end: Optional[str] = None
    # ent#365 — who the report is FOR. Absent = operator-only, which is what
    # every report published before this field meant. The address is checked at
    # the router against the agent's own roster: an agent may hand a report to
    # someone it already talks to, never to an arbitrary address.
    audience_email: Optional[str] = Field(None, max_length=320)
    # ent#606 — who the report is FOR, as a ROLE the platform resolves through
    # the agent's assignments (`services/role_addressing`), never a person the
    # agent picks. Mutually exclusive with `audience_email`, which stays accepted
    # (deprecated) for two releases. Neither = operator-only, as before.
    # trinity-enterprise#1853: or a canon role id, ``role:<id>``.
    to: Optional[str] = Field(None, max_length=128)
    # The turn the agent is publishing from. Used ONLY to resolve which
    # Workspace chat the deliverable card belongs in, server-side — the session
    # is never accepted from the agent, or a report could be posted into a
    # conversation the agent was never part of.
    execution_id: Optional[str] = Field(None, max_length=128)

    @field_validator("to")
    @classmethod
    def _check_to(cls, v: Optional[str]) -> Optional[str]:
        return _role_address(v, ("primary", "approver", "viewer", "operator"))

    @field_validator("audience_email")
    @classmethod
    def _normalize_audience(cls, v: Optional[str]) -> Optional[str]:
        # Shape only — reachability is the router's check, and it is the one
        # that matters. One rule, `utils/addressee.py` (#2955): blank is
        # "absent" (so the audience column never holds ''), anything else
        # that is not email-shaped is refused by name.
        return _validate_audience_email(v)

    @field_validator("report_type")
    @classmethod
    def _check_report_type(cls, v: str) -> str:
        if not _REPORT_TYPE_RE.match(v):
            raise ValueError(
                "report_type must be namespaced lower_snake segments joined by "
                "'.', e.g. 'recon.weekly_summary'"
            )
        return v

    @field_validator("period_start", "period_end")
    @classmethod
    def _check_period_iso(cls, v: Optional[str]) -> Optional[str]:
        return _validate_iso8601(v)

    @model_validator(mode="after")
    def _check_period_order(self) -> "ReportCreate":
        if self.period_start and self.period_end and self.period_start > self.period_end:
            raise ValueError("period_start must be <= period_end")
        return self


class TelemetrySharingUpdate(BaseModel):
    """PUT body for Tier-2 opt-in fleet sharing consent (ent#12).

    ``enabled`` is the reversible, default-off consent. ``backfill_days`` (only
    meaningful on enable) is the disclosed history window included in the
    consent-time backfill share. Anonymized aggregates only — no PII.
    """
    enabled: bool
    backfill_days: Optional[int] = Field(None, ge=0, le=3650)


class OperatorIntakeUpdate(BaseModel):
    """PUT body for the operator-intake Settings surface (ent#463).

    Three intents share the endpoint, distinguished by ``enabled`` and the
    presence of contact fields:

    * **Opt-in and submit** — ``enabled=true`` with an ``email``: writes the
      durable consent flag and, on a fresh install, fires the at-most-once
      hosted intake POST via the existing service.
    * **Opt-in without submitting** — ``enabled=true`` on an install that has
      already submitted: records durable consent, no re-send (marker preserved).
    * **Opt-out** — ``enabled=false``: records durable decline, no rollback of a
      prior submission (the record was sent; contact support to request
      deletion).

    Field constraints mirror ``SetupPasswordRequest`` for the operator-profile
    fields so the two producers can't diverge on shape.
    """
    enabled: bool
    email: Optional[str] = Field(None, max_length=254)
    company: Optional[str] = Field(None, max_length=200)
    name: Optional[str] = Field(None, max_length=200)
    role: Optional[str] = Field(None, max_length=200)
    use_case: Optional[str] = Field(None, max_length=500)


class ProductEventCreate(BaseModel):
    """Request body for a local product-event beacon (ent#184).

    ``event_type`` is validated against a fixed allow-list at the router (unknown
    → 422) so the local table can't be spammed with arbitrary strings. Local-only,
    zero egress — one local row per accepted event.
    """
    event_type: str = Field(..., min_length=1, max_length=64)
    context: Optional[Dict] = None  # small optional metadata (byte-capped at the router)


class ReportSummary(BaseModel):
    """List-response model — metadata only, never carries ``payload`` (#918)."""
    id: str
    agent_name: str
    report_type: str
    title: str
    display_hint: Optional[str] = None
    schema_version: int = 1
    period_start: Optional[str] = None
    period_end: Optional[str] = None
    created_at: str
    # ent#365: who the report was produced for (NULL = operator-facing). On the
    # access-controlled REST surfaces only — deliberately NOT on the `/ws`
    # broadcast, which is SCOPE_ALL and unfiltered (the #918 rule).
    addressed_to: Optional[str] = None

    class Config:
        from_attributes = True


class Report(ReportSummary):
    """Detail-response model — full row including the decoded ``payload``."""
    user_id: Optional[int] = None
    payload: Dict


class ReportCreated(Report):
    """The answer to a publish. ``delivery`` is set only for a report an agent
    receives through its seat (trinity-enterprise#1853): ``started``,
    ``queued``, ``waiting_for_approval`` or ``not_delivered`` with
    ``delivery_reason``. The report is stored in every case."""
    delivery: Optional[str] = None
    delivery_reason: Optional[str] = None


class FleetReportStats(BaseModel):
    """Aggregate stat-card data for the fleet Reports view (#918)."""
    total: int
    by_type: Dict[str, int]
    agents: int


# ============================================================================
# Execution Queue Models (Parallel Execution Prevention)
# ============================================================================

class ExecutionSource(str, Enum):
    """Source of an execution request."""
    USER = "user"       # User chat via UI
    SCHEDULE = "schedule"  # Scheduled task
    AGENT = "agent"     # Agent-to-agent via MCP


class TaskExecutionStatus(str, Enum):
    """
    Canonical status values for task/schedule executions (RELIABILITY-005).

    State machine — allowed transitions and authorized writers:

        [create]  → QUEUED       writer: TaskExecutionService / BacklogService
        QUEUED    → RUNNING      writer: BacklogService (drain) / TaskExecutionService
        RUNNING   → SUCCESS      writer: TaskExecutionService (agent HTTP response — always wins)
        RUNNING   → FAILED       writer: TaskExecutionService / CleanupService (guarded: no overwrite of terminal)
        RUNNING   → CANCELLED    writer: terminate handler (guarded)
        RUNNING   → PENDING_RETRY writer: scheduler retry handler (#271)
        PENDING_RETRY → RUNNING  writer: scheduler retry dispatch
        any       → SKIPPED      writer: TaskExecutionService (capacity overflow path)

    CAS invariant (db/schedules.py update_execution_status): SUCCESS writes are
    unconditional; all other terminal writes are blocked if the row is already
    in a terminal state, preventing cleanup paths from overwriting a real completion.
    """
    QUEUED = "queued"          # Persisted async task waiting for a free slot (BACKLOG-001)
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"
    PENDING_RETRY = "pending_retry"  # Awaiting retry dispatch (#271)


class ActivityCloseOutcome(Enum):
    """Tri-state result of closing an activity (#1804).

    One boolean cannot answer both questions the callers ask. ``routers/
    internal.py`` needs "did this row exist" (it 404s); ``activity_service``
    needs "did anything change" (it broadcasts). Once the close is a lattice
    CAS (``db/activities.py::_close_predicate``), an idempotent no-op close is a
    *designed* outcome, so the two answers diverge routinely — hence three
    states, not two.

    Lives in ``models`` (not ``db/activities``) deliberately: it is a contract
    type shared by the db layer and the service layer, like ``ActivityState``
    beside it, and callers compare it by **identity**. ``models`` is the leaf
    everything imports from and nothing re-imports, so the enum object stays
    the same one across a test harness that evicts ``db.*`` from ``sys.modules``
    — otherwise two distinct enum classes exist and every ``is`` check silently
    goes False.
    """

    UPDATED = "updated"                # the CAS won — broadcast
    ALREADY_CLOSED = "already_closed"  # row exists, predicate refused — no clobber
    NOT_FOUND = "not_found"            # no such activity — 404 here, and only here


def activity_state_for_terminal(status) -> "ActivityState":
    """Map a terminal execution status to the activity state that closes its
    dispatch activity (#1332).

    SUCCESS → COMPLETED, CANCELLED → CANCELLED, everything else → FAILED.

    A cancelled execution must read as a distinct, non-failure terminal so
    activity-derived views (collaboration timeline, replay, needs-attention)
    don't collapse it into FAILED. ``status`` accepts a ``TaskExecutionStatus``
    or its bare string value (both compare equal — str-backed enum). The
    explicit ``else`` keeps a future status (e.g. PENDING_RETRY) deterministic.
    """
    if status == TaskExecutionStatus.SUCCESS:
        return ActivityState.COMPLETED
    if status == TaskExecutionStatus.CANCELLED:
        return ActivityState.CANCELLED
    return ActivityState.FAILED


class BusinessStatus(str, Enum):
    """
    Business validation status for task executions (VALIDATE-001).

    Separate from technical TaskExecutionStatus — an execution can complete
    successfully (technical status) but fail business validation.
    """
    PENDING_VALIDATION = "pending_validation"  # Execution completed, awaiting validation
    VALIDATED = "validated"                     # Validation passed
    FAILED_VALIDATION = "failed_validation"    # Validation found incomplete/incorrect work
    SKIPPED = "skipped"                        # Validation not configured for this schedule
    # #2959: the run left nothing to inspect (empty response), so no verdict
    # was possible. Never files the "Validation Failed" alert; never a PASS.
    VALIDATION_UNAVAILABLE = "validation_unavailable"
    # The run had the access of the person who started it (a reviewed Run
    # now), not its schedule's own, so no validation turn followed it.
    NOT_VALIDATED_CALLER_ACCESS = "not_validated_caller_access"


class QueueItemStatus(str, Enum):
    """Status of an execution request in the in-memory/Redis execution queue."""
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    TIMEOUT = "timeout"


class Execution(BaseModel):
    """
    Represents an execution request in the agent queue.

    Used to track and serialize requests for platform-level queuing.
    Only one execution can run per agent at a time.
    """
    id: str                                    # UUID
    agent_name: str
    source: ExecutionSource
    source_agent: Optional[str] = None         # If source == AGENT
    source_user_id: Optional[str] = None       # User who triggered
    source_user_email: Optional[str] = None    # User email for tracking
    message: str                               # The chat message
    queued_at: datetime
    started_at: Optional[datetime] = None
    status: QueueItemStatus = QueueItemStatus.QUEUED

    class Config:
        json_encoders = {
            # Use to_utc_iso to ensure 'Z' suffix for frontend compatibility
            datetime: lambda v: to_utc_iso(v) if v else None
        }


class QueueStatus(BaseModel):
    """Status of an agent's execution queue."""
    agent_name: str
    is_busy: bool
    current_execution: Optional[Execution] = None
    queue_length: int
    queued_executions: List[Execution] = []


# ============================================================================
# System Manifest Models (Recipe-based Multi-Agent Deployment)
# ============================================================================

# ent#126: cap on a manifest accepted over the wire OR read from the bundled
# catalog. Generous — the largest bundled manifest is ~2 KB — so it bounds abuse
# without constraining a real fleet definition.
MANIFEST_MAX_BYTES = 256 * 1024


class SystemAgentConfig(BaseModel):
    """Configuration for a single agent in a system manifest."""
    template: str  # e.g., "github:Org/repo" or "local:scout" (#1759: must resolve, or create 400s)
    resources: Optional[dict] = None  # {"cpu": "2", "memory": "4g"}
    folders: Optional[dict] = None  # {"expose": bool, "consume": bool}
    schedules: Optional[List[dict]] = None  # [{name, cron, message, ...}]
    tags: Optional[List[str]] = None  # Additional tags for this agent (ORG-001 Phase 4)
    # trinity-enterprise#704: what each member is — "agent" (its repository IS
    # the agent) or "deployment" (a deployment of a codebase). Omitted → the
    # platform default (AgentConfig.kind, ent#705).
    kind: Optional[Literal["agent", "deployment"]] = None
    # trinity-enterprise#1383: the runtime this member is created on, and its
    # model. Omitted → the same precedence as any create (the template's own
    # `runtime:` block still wins).
    runtime: Optional[str] = None
    runtime_model: Optional[str] = None
    # trinity-enterprise#1030: library skills and skill sets (ent#530) this
    # member holds. Additive: what is missing is assigned, an extra is
    # reported, nothing is ever unassigned.
    skills: Optional[List[str]] = None
    skill_sets: Optional[List[str]] = None
    # trinity-enterprise#1030 CP2: admin capabilities (`db.capability_grants.
    # CAPABILITIES`) this member holds. Written only by an admin in a signed-in
    # session — the grant route's own gate; otherwise reported as held back.
    # An extra is reported, never revoked.
    grants: Optional[List[str]] = None
    # trinity-enterprise#1030 CP3: the approval map — `{<skill>: {approver,
    # deadline_hours}}`. Written through the gate map's own `set_gate`, so its
    # admission is the route's; a stored gate the manifest does not name is
    # reported, never cleared.
    gates: Optional[Dict[str, Dict[str, Any]]] = None
    # trinity-enterprise#1030 CP4: the canon seat the AGENT holds, written
    # only through an assignment module's optional writer; and the seats a
    # PERSON must fill, by role and kind — never a person, reported only.
    seat: Optional[str] = None
    person_seats: Optional[List[Dict[str, str]]] = None
    # trinity-enterprise#1030 CP5: `deploy: false` names a member the system
    # has without running it (verdict `declared_only`): never created, never
    # reconciled, never deleted, and not stored platform-side.
    deploy: bool = True
    # trinity-enterprise#1109: the `.env` variable NAMES this member needs
    # (never values). Parsed, validated and previewed; the platform prompts
    # for nothing — the agent reading the manifest asks for each missing one.
    credentials: Optional[List[str]] = None
    # trinity-enterprise#1512: turns for a task, turns for a chat, time limit
    # (`utils/run_limits.py` bounds). None → the platform default.
    run_limits: Optional[Dict[str, int]] = None


class SystemPermissions(BaseModel):
    """Permission configuration for system agents."""
    preset: Optional[str] = None  # "full-mesh", "orchestrator-workers", "none"
    explicit: Optional[Dict[str, List[str]]] = None  # {"orchestrator": ["worker1", "worker2"]}


class SystemViewConfig(BaseModel):
    """Configuration for auto-creating a System View on deploy (ORG-001 Phase 4)."""
    name: str  # Display name for the view
    icon: Optional[str] = None  # Emoji icon
    color: Optional[str] = None  # Hex color
    shared: bool = True  # Visible to all users?


class SystemManifest(BaseModel):
    """Parsed system manifest from YAML."""
    name: str
    description: Optional[str] = None
    prompt: Optional[str] = None
    agents: Dict[str, SystemAgentConfig]
    permissions: Optional[SystemPermissions] = None
    # ORG-001 Phase 4: Tags and System View support
    default_tags: Optional[List[str]] = None  # Applied to all agents in manifest
    system_view: Optional[SystemViewConfig] = None  # Auto-create System View on deploy
    # trinity-enterprise#1030: how a manifest key maps to a member name.
    # `prefixed` (today) names member `x` of system `s` `s-x`; `bare` names it
    # `x`. A plain `str`, not a Literal, so `validate_manifest` can refuse any
    # other value with a NAMED 400 rather than a raw Pydantic dump.
    naming: str = "prefixed"
    # ent#126: top-level keys the parser does not recognise, recorded so
    # `validate_manifest` can WARN about them. Silently dropping them is how
    # `trinity_prompt:` (a typo for `prompt:`) sat in a shipped manifest doing
    # nothing. Warned, never rejected — rejecting would 400 manifests that
    # deploy today.
    unknown_keys: List[str] = []
    # #2373: the same record, one level down. `parse_manifest` reads five
    # per-agent keys and dropped the rest in silence, so `agents.x.credentials:`
    # / `skills:` / `display_label:` vanished with no warning while a top-level
    # typo already warned. {agent short name: [unknown keys]}
    unknown_agent_keys: Dict[str, List[str]] = {}


class SystemDeployRequest(BaseModel):
    """Request to deploy a system from YAML manifest."""
    # #1884: the raw YAML is parsed by `system_service.parse_manifest`, which
    # applies the size / expansion-cost / duplicate-key guards mirroring the MCP
    # pipeline reader (#919). Not validated here — a Pydantic field cannot see
    # YAML structure.
    manifest: str  # Raw YAML string
    dry_run: bool = False
    # trinity-enterprise#125: abort on the first agent-create failure (legacy
    # behavior) instead of the default best-effort continue-and-report.
    strict: bool = False


class SystemDeployFailure(BaseModel):
    """One agent that failed to create during a system deploy (trinity-enterprise#125)."""
    name: str  # Final (resolved) agent name
    short_name: str  # Short name from the manifest
    template: str
    reason: str  # Sanitized, truncated failure reason
    status_code: Optional[int] = None  # Original HTTP status when the failure was an HTTPException


class SystemSchedulePreview(BaseModel):
    """One schedule a manifest would create, as shown in the dry-run preview (ent#126).

    Mirrors what `create_schedules` would build, including its `.get()` defaults
    — `enabled` in particular defaults to True, which is why a manifest that
    merely lists a schedule starts autonomous executions on deploy.
    """
    agent: str  # Final (resolved) agent name
    short_name: str
    name: str
    cron: str
    message: str
    enabled: bool
    timezone: str
    description: Optional[str] = None


class BundledManifestSummary(BaseModel):
    """One manifest shipped in `config/manifests/`, as listed in the catalog (ent#126)."""
    id: str  # Filename stem — the {manifest_id} path parameter
    filename: str
    # None when the file could not be parsed; the card still renders, with `reason`.
    name: Optional[str] = None
    description: Optional[str] = None
    agent_count: int = 0
    templates: List[str] = []
    schedule_count: int = 0
    # True when the manifest carries a top-level `prompt:`, which OVERWRITES the
    # platform-wide trinity_prompt for every agent when an admin deploys it (#4025:
    # anyone else's deploy leaves it alone and says so). A property of the manifest,
    # not of the caller: the preview gives the caller-specific answer.
    sets_prompt: bool = False
    permissions_preset: Optional[str] = None
    # parse + validate + the same side-effect-free template/resource preflight the
    # dry-run uses. Named `valid` only because all three ran; a parse-only check
    # would be `parseable`.
    valid: bool = False
    reason: Optional[str] = None  # Why it is not valid (short, human-readable)
    # At least one agent this manifest would create already exists, so deploying
    # produces `_N`-suffixed duplicates.
    already_deployed: bool = False


class BundledManifestDetail(BundledManifestSummary):
    """A bundled manifest plus its raw YAML, for loading into the editor (ent#126)."""
    manifest: str  # Raw YAML text


class SystemDeployResponse(BaseModel):
    """Response from system deployment."""
    # "deployed" (all created) | "partial" (some failed) | "failed" (none created)
    # | "valid" (dry_run, will deploy) | "invalid" (dry_run, blockers in `failed`,
    # #1841) — trinity-enterprise#125
    status: str
    system_name: str
    agents_created: List[str]  # Final agent names created
    agents_to_create: Optional[List[dict]] = None  # For dry_run: [{name, template}]
    # #4130: final names of the `deploy: false` members, skipped and never
    # created (the `warnings` line stays beside it). Every branch sets it.
    agents_declared_only: List[str] = []
    prompt_updated: bool
    permissions_configured: int = 0
    schedules_created: int = 0
    tags_configured: int = 0  # ORG-001 Phase 4: Number of tags applied
    system_view_created: Optional[str] = None  # ORG-001 Phase 4: View ID if created
    warnings: List[str] = []
    failed: List[SystemDeployFailure] = []  # trinity-enterprise#125: per-agent create failures
    # ent#126 dry-run preview fields (None on a real deploy). Computed by the
    # SAME pure resolvers the writers consume, so the preview cannot drift from
    # what deploy actually does.
    #
    # `permission_edges` is {source: targets} rather than the resolver's ordered
    # pair list: write ORDER does not matter for display, and the sources are
    # unique by construction (each branch writes any given agent at most once —
    # explicit's clear phase and set phase are disjoint), so collapsing to a dict
    # is lossless for the set of writes.
    permission_edges: Optional[Dict[str, List[str]]] = None
    schedules_preview: Optional[List[SystemSchedulePreview]] = None
    # `system_view_created` is None both when a view was never requested AND when
    # creating it failed (create_system_view swallows the exception), so a caller
    # cannot tell "no view wanted" from "view lost". This disambiguates it: the
    # frontend needs it to choose its post-deploy navigation, and a requested view
    # that failed also appends a warning.
    system_view_requested: bool = False


# ============================================================================
# System apply (trinity-enterprise#695): reconcile a live system to its manifest
# ============================================================================


class SystemApplyRequest(BaseModel):
    """Request to reconcile a live system to a manifest (`POST /api/systems/apply`).

    `extra="forbid"`: a stray `mode` or `strict` is a 422, never silently
    dropped. Silently dropping an unknown key is exactly how a `mode: "apply"`
    sent to `/deploy` on an older build would run CREATE and suffix the fleet.

    `dry_run` defaults to TRUE (unlike `SystemDeployRequest`): a verb that
    changes live agents previews unless the caller says otherwise, the teardown
    precedent.
    """
    model_config = ConfigDict(extra="forbid")

    manifest: str  # Raw YAML string, parsed by `system_service.parse_manifest`
    dry_run: bool = True


class SystemApplyChange(BaseModel):
    """One difference apply found on a member.

    `action` is `write` (apply changes it on a real run) or `report` (apply
    tells you and leaves it). A member whose changes are all `report` is
    `unchanged`: AC1 counts writes, not notices.
    """
    field: str
    action: Literal["write", "report"]
    code: str
    current: Optional[Any] = None
    desired: Optional[Any] = None
    note: Optional[str] = None


class SystemApplyMember(BaseModel):
    """One declared member and what apply does to it."""
    name: str
    short_name: str
    verdict: Literal["create", "update", "unchanged", "blocked", "declared_only"]
    changes: List[SystemApplyChange] = []
    # A stored configuration the running container does not have yet, from the
    # platform's own drift predicates; independent of this run's writes. Apply
    # never restarts an existing member.
    restart_required: bool = False
    # None on a dry run or a refused run, and for a declared-only member (nothing
    # is planned or attempted for it, #4130); otherwise whether every write
    # planned for this member succeeded.
    applied: Optional[bool] = None
    # trinity-enterprise#1030: the config groups the platform could not
    # observe for this member (no hook answers them on this install) — never
    # "in sync" and never a blocker. A READ ERROR is not unobserved: it is the
    # retryable `member_reads_unavailable` blocker.
    unobserved: List[str] = []


class SystemApplyDrift(BaseModel):
    """A tagged member of the system that the manifest does not declare.

    Reported, never deleted, stopped or renamed (AC3)."""
    name: str
    evidence: str  # "tag" | "both" (a prefix-only member blocks instead)
    note: Optional[str] = None


class SystemApplyBlocker(BaseModel):
    """A reason the whole run is refused before any write."""
    code: str
    member: Optional[str] = None
    detail: str
    remedy: str
    retryable: bool = False


class SystemApplyPromptVerdict(BaseModel):
    """The platform-wide `trinity_prompt` (written only by an admin)."""
    verdict: Literal["unchanged", "update", "not_declared", "requires_admin"]
    note: Optional[str] = None


class SystemApplyViewVerdict(BaseModel):
    """The auto-created system view."""
    verdict: Literal["unchanged", "create", "not_requested", "ambiguous"]
    id: Optional[str] = None
    changes: List[SystemApplyChange] = []


class SystemApplyFailure(BaseModel):
    """One write that did not land on a real run."""
    name: str
    short_name: str
    step: str
    reason: str  # Sanitized, truncated (`system_service._failure_reason`)
    # What the write was for when a step writes more than one thing on a
    # member — the skill(s), set, gate's skill, capability, seat, edge target
    # or tag (#4130); None for a member-wide write.
    key: Optional[str] = None


class SystemApplyAdoption(BaseModel):
    """A live agent a `naming: bare` manifest adopts (trinity-enterprise#1030).

    `tags` are the agent's tags before adoption: the platform keeps no registry
    of system names, so it SHOWS them rather than guessing whether one is
    another system's (in which case the agent will belong to two systems).
    """
    name: str
    tags: List[str] = []


class SystemApplyResponse(BaseModel):
    """Response from `POST /api/systems/apply` (trinity-enterprise#695).

    `status`: `valid` (dry run, no blockers) | `invalid` (dry run, blockers) |
    `refused` (real run, blockers, nothing written) | `applied` (every
    attempted write succeeded, including none planned) | `partial` (some
    failed) | `failed` (every attempted write failed). A separate model from
    `SystemDeployResponse`, whose five-valued `status` stays untouched (AC6).
    """
    mode: Literal["apply"] = "apply"
    dry_run: bool
    system_name: str
    status: Literal["valid", "invalid", "refused", "applied", "partial", "failed"]
    members: List[SystemApplyMember] = []
    drift: List[SystemApplyDrift] = []
    blockers: List[SystemApplyBlocker] = []
    prompt: SystemApplyPromptVerdict
    system_view: SystemApplyViewVerdict
    failed: List[SystemApplyFailure] = []
    warnings: List[str] = []
    # trinity-enterprise#1030: agents this run adopts (dry run) or adopted
    # into the system by tagging it, kept apart from `members` because adoption
    # is when an agent joins `restart_system` / teardown's reach.
    # #4130: a dry run lists the plan; a refused run lists nobody; a real run
    # lists only the members whose system tag landed.
    adopted: List[SystemApplyAdoption] = []
    # trinity-enterprise#1030: per config group — `skills`, `grants`, `gates`,
    # `roles` — and `members`, each `{"write": n, "report": n, "unobserved": n}`
    # (services/system_apply/summary.py). `grants` also carries `held_back:
    # [{"name", "grants": [...]}]` and `roles` `held_back: [{"name", "seat"}]`,
    # so a grant or seat the CALLER's credential could not write is loud
    # (theme 3). Blocked members are counted nowhere. #4130: `write` is the
    # plan on a dry run ("would make") and only the LANDED writes on a real
    # run, each by its own key (two sets on one member, one held: 1), none on
    # a refused run; `report` / `unobserved` are plan counts.
    summary: Dict[str, Dict[str, Any]] = {}
    # What a real run actually did, for the router's audit row and its thin
    # `agent_tags_changed` triggers (never the plan: a create that failed is
    # not a create). Private: never serialized.
    _tags_written: List[str] = PrivateAttr(default_factory=list)
    _created: List[str] = PrivateAttr(default_factory=list)
    _writes_ok: Dict[str, int] = PrivateAttr(default_factory=dict)


# ============================================================================
# Local Agent Deployment Models
# ============================================================================

class CredentialImportResult(BaseModel):
    """Result of importing a single credential."""
    status: str  # "created", "reused", "renamed"
    name: str
    original: Optional[str] = None  # Original name if renamed


class VersioningInfo(BaseModel):
    """Versioning information for local agent deployment."""
    base_name: str
    previous_version: Optional[str] = None
    previous_version_stopped: bool = False
    new_version: str


class DeployManifestEntry(BaseModel):
    """One entry of the embedded deploy integrity manifest (#2060).

    The caller computes `.trinity-manifest.json` from the disk tree and ships
    it INSIDE the archive; the backend verifies the extracted tree against it
    (post-extract AND post-copy). Regular files carry `sha256`, symlinks carry
    `link_target` (exactly one of the two — enforced at parse in
    `deploy._load_manifest`, not here, so the parse error is a named 400
    `MANIFEST_INVALID` rather than a generic validation shape). Directories
    are omitted. Paths are relative to the agent root.
    """
    path: str
    sha256: Optional[str] = None
    link_target: Optional[str] = None


class DeployLocalRequest(BaseModel):
    """Request to deploy a local agent."""
    archive: str  # Base64-encoded tar.gz
    name: Optional[str] = None  # Override name from template.yaml
    credentials: Optional[Dict[str, str]] = None  # Optional credentials to inject {KEY: value}
    # #2060: when true, an archive without an embedded .trinity-manifest.json
    # is refused (400 MANIFEST_REQUIRED). The MCP tool sets this in tool CODE
    # (not a model-controlled parameter); the raw HTTP default stays False so
    # manifest-less legacy deploys (shipped CLI, abilities plugin) keep working
    # with `verified: false` + a warning.
    require_manifest: Optional[bool] = False


# Maximum credentials allowed per deploy-local request
MAX_DEPLOY_CREDENTIALS = 100


class DeployLocalResponse(BaseModel):
    """Response from local agent deployment."""
    status: str  # "success" or "error"
    agent: Optional[AgentStatus] = None
    versioning: Optional[VersioningInfo] = None
    credentials_imported: Optional[Dict[str, str]] = None  # Files found in archive
    credentials_injected: Optional[int] = None  # Count of credentials injected
    warnings: List[str] = []  # Advisory deploy-time warnings (e.g. MCP credential gaps)
    error: Optional[str] = None
    code: Optional[str] = None  # Error code for machine-readable errors
    # #2060 evidence fields — a deploy must prove what landed.
    verified: bool = False  # True only when a manifest was present AND both verification points passed
    files_expected: Optional[int] = None   # manifest regular-file entries (None = no manifest)
    files_deployed: Optional[int] = None   # regular files at the deployed template (manifest member excluded)
    symlinks_deployed: Optional[int] = None
    compatibility_hard_count: Optional[int] = None  # post-deploy #668 STATIC report; None = unavailable (fail-open)


# ============================================================================
# Credential Injection Models (CRED-002: Simplified Credential System)
# ============================================================================

class CredentialInjectRequest(BaseModel):
    """Request to inject credential files directly into an agent.

    `mode: "replace"` (the default) writes `files` / `files_b64` whole — the
    original contract, unchanged. `mode: "merge"` (trinity-enterprise#1109)
    takes `env` only: each named `.env` variable is set in place through the
    sink's read-patch-inject leaf and every other byte is kept, so a caller
    on another instance can land one credential without holding the file.
    """
    files: Dict[str, str] = {}       # text files: {".env": "KEY=value\n...", ".mcp.json": "{}"}
    files_b64: Dict[str, str] = {}   # binary files: {path: base64(content)} (#11 — .p12/.pfx/DER)
    mode: Literal["replace", "merge"] = "replace"
    env: Dict[str, str] = {}         # merge only: {NAME: value} lines to set in `.env`


class CredentialInjectResponse(BaseModel):
    """Response from credential injection."""
    status: str  # "success"
    files_written: List[str]
    message: str


class CredentialExportResponse(BaseModel):
    """Response from exporting credentials to encrypted file."""
    status: str  # "success"
    encrypted_file: str  # Path to .credentials.enc
    files_exported: int


class CredentialImportResponse(BaseModel):
    """Response from importing credentials from encrypted file."""
    status: str  # "success"
    files_imported: List[str]
    message: str


# ============================================================================
# Guided Credential Setup (trinity-enterprise#127)
# ============================================================================

class CredentialRequirement(BaseModel):
    """One credential variable an agent needs, with its live status.

    RENDERING CONTRACT — binding, and enforced by component tests rather than by
    this model, because it is about the DOM the fields land in:

    * `title`, `description`, `source`, `default` and `errors[]` are
      author-controlled text that reaches an operator. Interpolate them as TEXT
      only. Do NOT route them through `utils/markdown.js`: for these fields
      markdown is a WIDENING, since it hands the template author an arbitrary
      `[label](url)` surface immediately beside a credential input, which defeats
      the point of having one validated `setup_url`. `v-html` stays banned
      (H-005).
    * The anchor text for `setup_url` MUST be `setup_url_display_host`, never
      `title`. `<a href="https://evil.tld">OpenAI API keys</a>` recreates the
      userinfo attack in pure HTML with no validator in the way — and
      `_setup_url_error` rejects `user@host` precisely to stop label/destination
      divergence.
    * `setup_url_display_host is None` means the host could not be verified:
      render the URL as INERT TEXT, not a link.
    * `secret is True` (the default) MUST mask the input.
    * `format` is an OPEN vocabulary — never map an unrecognised value onto a DOM
      attribute (`type`, `pattern`) without a client-side allowlist.
    """

    name: str
    title: str
    description: Optional[str] = None
    # Tri-state: True | False | "unknown". `"unknown"` means the template author
    # never opted in (a bare `- FOO`), and rendering it as required cries wolf on
    # every legacy template. It never counts toward `summary.blocking`.
    required: Union[bool, str] = "unknown"
    # Fail-safe default: mask until an author says otherwise.
    secret: bool = True
    format: Optional[str] = None
    # A PLACEHOLDER, never a prefilled value, and suppressed entirely by the UI
    # unless `secret is False`. Nothing enforces the schema's "NEVER put a real
    # credential here", so an author — or a prompt-injected agent rewriting its
    # own template.yaml — could set `default: "sk-attacker-controlled"`; prefilling
    # it turns author YAML into a one-click credential write, and `secret: true`
    # would MASK the field, making it less likely the operator reads what they
    # submit. `default` exists for `"./Brain"`-style paths, i.e. the
    # `secret: false` case.
    default: Optional[str] = None
    source: Optional[str] = None
    # True for a name observed in `.mcp.json.template` / `.env.example` but never
    # declared (`state: "declaration_incomplete"`). Advisory rows are never
    # required and never blocking.
    advisory: bool = False
    status: str  # "set" | "missing" | "unknown"
    setup_url: Optional[str] = None
    setup_url_display_host: Optional[str] = None
    setup_url_registrable: Optional[str] = None
    setup_url_verified: bool = False


class CredentialRequirementsSummary(BaseModel):
    """Server-computed counts, so a badge and its headline cannot drift."""

    total: int = 0
    set: int = 0
    missing: int = 0
    unknown: int = 0
    # `required is True AND status == "missing"`. Excludes `required == "unknown"`
    # and every advisory row by construction.
    blocking: int = 0
    # Platform-injected variables are dropped from `requirements` (they are never
    # the operator's to set) but counted here, so the exclusion stays visible.
    platform_injected_excluded: int = 0
    advisory: int = 0


class CredentialRequirementsResponse(BaseModel):
    """Per-agent credential checklist (trinity-enterprise#127)."""

    agent_name: str
    # `degraded` DOMINATES `no_credentials_required` unconditionally — a degraded
    # lookup and a genuinely credential-free agent produce an identical empty
    # requirement set, and "Ready" is the one state nobody investigates.
    state: str  # ok | no_credentials_required | declaration_incomplete | degraded
    requirements_source: str  # live_workspace | catalog | none
    status_source: str  # live | unavailable
    degraded_reason: Optional[str] = None
    requirements: List[CredentialRequirement] = []
    summary: CredentialRequirementsSummary = CredentialRequirementsSummary()
    # The normalizer's sanitized messages: non-printables stripped and
    # length-capped, but NOT HTML-escaped. Text-interpolate only.
    errors: List[str] = []




# ============================================================================
# GitHub PAT Propagation Models (#211)
# ============================================================================

class AgentPropagationStatus(BaseModel):
    """Per-agent result when propagating the global GitHub PAT."""
    agent_name: str
    # "updated", "skipped_per_agent_pat", "skipped_no_pat", "failed",
    # "skipped_env_unreadable" (trinity-enterprise#1073: .env not readable as text, left untouched),
    # "skipped_token_broker" (trinity-enterprise#1278: fetches its own token per git operation)
    # "skipped_app_working_branch" (trinity-enterprise#1279: a working branch created through the GitHub App never holds the platform PAT)
    status: str
    error: Optional[str] = None
    # #1967: whether the LIVE git remote was re-templated. The `.env` write only
    # takes effect on the next restart, so this is the field that says whether
    # fetch/push work *now*. Optional with a None default: it is genuinely
    # unknown on the pre-skip and failure paths, and "unknown" must stay
    # distinguishable from "attempted and did not happen".
    remote_updated: Optional[bool] = None


class GithubPatPropagationResult(BaseModel):
    """Aggregate result of a GitHub PAT propagation run."""
    total_running: int
    updated: List[str]
    skipped: List[AgentPropagationStatus]
    failed: List[AgentPropagationStatus]
    # #1967: how many of `updated` also got their live remote re-templated.
    # `updated` alone overstates the fix — an agent whose `.env` was rewritten
    # but whose remote was not is still authenticating with the revoked token
    # until it restarts, which is the silent failure this issue reports.
    remotes_updated: int = 0


# =============================================================================
# Outbound File Sharing (FILES-001)
# =============================================================================

class ShareFileMcpRequest(BaseModel):
    """Body for POST /api/agents/{agent_name}/shared-files (MCP path).

    The agent_name lives in the URL, so the body only needs the
    per-share parameters.
    """
    filename: str = Field(..., min_length=1, max_length=255)
    display_name: Optional[str] = Field(default=None, max_length=255)
    expires_in: Optional[int] = None
    # Effect-scoped idempotency (#1084): a re-run of the same turn sharing the
    # same file replays the original signed URL instead of minting a new token.
    execution_id: Optional[str] = Field(default=None, max_length=200)
    dedup_label: str = Field(default="", max_length=200)
    # ent#549 — the ONE override. By default a shared file is for the person the
    # turn was for, and the platform decides that; an agent may instead name a
    # different person on its own roster. Validated against the roster in the
    # service, exactly as `ReportCreate.audience_email` is — same name, same
    # rule, one vocabulary.
    audience_email: Optional[str] = Field(default=None, max_length=320)

    @field_validator("audience_email")
    @classmethod
    def _normalize_audience(cls, v: Optional[str]) -> Optional[str]:
        # Shape only — reachability is the service's check. One rule,
        # `utils/addressee.py` (#2955): the empty string is "absent", so
        # "unaddressed" has exactly one spelling; anything else that is not
        # email-shaped is refused by name.
        return _validate_audience_email(v)


class ShareFileResponse(BaseModel):
    """Response payload for a successful share."""
    file_id: str
    url: str
    expires_at: str
    size_bytes: int
    mime_type: Optional[str] = None
    # ent#549 — honest status, in the names `set_canvas` already uses (#2577).
    # True: the person in this conversation finds the file in their Files tab.
    # False: the platform could not tell which conversation the share came from,
    # so the file is the owner's only — `visibility_note` says how to fix that.
    # None: no claim (a turn with no person, or an address the agent chose).
    visible_to_requester: Optional[bool] = None
    visibility_note: Optional[str] = None
    # Echoed only when the agent supplied `audience_email`. An address the
    # platform resolved is never returned to the model.
    addressed_to: Optional[str] = None


class SharedFileInfo(BaseModel):
    """One row in the owner's file-sharing panel."""
    file_id: str
    filename: str
    size_bytes: int
    mime_type: Optional[str] = None
    url: str
    created_at: str
    expires_at: str
    download_count: int
    last_downloaded_at: Optional[str] = None
    # ent#549 — who the file is for. Declared here or `response_model` strips
    # them. Withheld from every key-authenticated caller by the route.
    addressed_to: Optional[str] = None
    addressed_to_channel: Optional[str] = None
    audience_source: Optional[str] = None


class SharedFilesList(BaseModel):
    """Response for GET /api/agents/{name}/shared-files."""
    agent_name: str
    files: List[SharedFileInfo]
    total_bytes: int
    quota_bytes: int


class ClientRosterEntry(BaseModel):
    """One external channel client in the Sharing-tab roster (#20).

    An outside person (no Trinity account) who has messaged the agent through a
    channel. `identity` is the channel-native handle (Telegram @username or
    numeric id, WhatsApp phone). `display_name`/`verified_email` are null when
    unknown; `last_active` is null for a row that has never recorded activity.
    Channel-extensible: Slack/VoIP slot in without a contract change.
    """
    channel: str
    identity: str
    display_name: Optional[str] = None
    verified_email: Optional[str] = None
    message_count: int = 0
    last_active: Optional[str] = None
    # trinity-enterprise#21 — the per-client controls. `client_id` is the
    # channel-native sender id the controls key on. `access`: `blocked` (the
    # owner blocked this client on this agent), `granted` (their verified email
    # is shared on this agent — revocable), `pending` (an access request awaits
    # a decision, `access_request_id`), else `none` (the agent's policy decides).
    client_id: str = ""
    access: str = "none"
    access_request_id: Optional[str] = None
    blocked_at: Optional[str] = None
    blocked_by_email: Optional[str] = None
    block_reason: Optional[str] = None


class ChannelClientRef(BaseModel):
    """One external channel client on one agent (trinity-enterprise#21)."""
    channel: str = Field(..., max_length=32)
    client_id: str = Field(..., min_length=1, max_length=256)


class ChannelClientBlockRequest(ChannelClientRef):
    reason: Optional[str] = Field(None, max_length=500)


class AgentDataImportResponse(BaseModel):
    """Response for POST /api/agents/{name}/data/import (#1169).

    `restored`/`skipped` come straight from the agent-server restore
    primitive (`restore_from_tar`); `skipped` entries fell outside the
    `data/**` allowlist or tripped a path-traversal guard.
    """
    agent_name: str
    restored: List[str]
    skipped: List[str]
    bytes_received: int


class AgentDefaultResourcesUpdate(BaseModel):
    """Body for PUT /api/settings/agent-defaults/resources (RES-001)."""
    cpu: Optional[str] = None
    memory: Optional[str] = None


class AgentDefaultAccessPolicyUpdate(BaseModel):
    """Body for PUT /api/settings/agent-defaults/access-policy (#1129)."""
    require_email: Optional[bool] = None


class SkillsLibraryAutomationUpdate(BaseModel):
    """Body for PUT /api/settings/skills-library (trinity-enterprise#236).

    Partial update — every field optional, an omitted field is left untouched,
    so toggling one flag can never silently reset the interval. The interval's
    range (300–86400) is enforced in the router so an out-of-range value returns
    a descriptive 400 rather than a generic 422.
    """
    auto_sync_enabled: Optional[bool] = None
    auto_sync_interval_seconds: Optional[int] = None
    auto_reinject_enabled: Optional[bool] = None


class QueueStallAlertMinutesUpdate(BaseModel):
    """Body for PUT /api/settings/queue-stall-alert-minutes (#4257).

    Range (5–1440) is enforced in the router so an out-of-range value returns a
    400 with a descriptive message rather than a generic 422.
    """
    value: int


class MaxParallelTasksCeilingUpdate(BaseModel):
    """Body for PUT /api/settings/max-parallel-tasks-ceiling (#506).

    Range (1–32) is enforced in the router so an out-of-range value returns a
    400 with a descriptive message rather than a generic 422.
    """
    value: int


class ProactiveRateLimitsUpdate(BaseModel):
    """Body for PUT /api/settings/proactive-rate-limits (#1609).

    All optional — only provided caps change. Each is an int per hour; ``0`` =
    unlimited. Range ([0, MAX]) is enforced in the router with a named 422.
    """
    slack_proactive_per_channel: Optional[int] = None
    slack_proactive_per_agent: Optional[int] = None
    telegram_proactive_per_group: Optional[int] = None
    telegram_proactive_per_agent: Optional[int] = None
    proactive_dm_per_recipient: Optional[int] = None


class AgentCapacityUpdate(BaseModel):
    """Body for PUT /api/agents/{name}/capacity (CAPACITY-001, #506)."""
    max_parallel_tasks: int


class DirectVoiceSettingsUpdate(BaseModel):
    """Body for PUT /api/settings/direct-voice (trinity-enterprise#1046). Partial."""
    enabled: Optional[bool] = None
    provider: Optional[Literal["auto", "gemini", "elevenlabs"]] = None


class BrainOrbSettingsUpdate(BaseModel):
    """Body for PUT /api/settings/brain-orb (trinity-enterprise#85).

    Partial update: only non-None booleans are written. `clear` lists flag
    names ("enabled" / "voice_enabled" / "write_enabled") whose stored
    override should be deleted, reverting that flag to its env/default value
    — without it the BRAIN_ORB_* env var is silently dead once a DB row
    exists. A flag may not appear in both a boolean field and `clear` (400).
    """
    enabled: Optional[bool] = None
    voice_enabled: Optional[bool] = None
    write_enabled: Optional[bool] = None
    clear: Optional[List[str]] = None


class ElevenLabsSettingsUpdate(BaseModel):
    """Body for PUT /api/settings/elevenlabs (trinity-enterprise#117).

    Partial update. ``api_key`` sets the ElevenLabs key (stored AES-256-GCM
    encrypted; never echoed back). ``default_voice_id`` sets the platform default
    voice the agent-level config falls back to. ``clear`` lists which to remove:
    "api_key" (revert to env/unavailable) and/or "default_voice_id". A field may
    not be both set and cleared (400).
    """
    api_key: Optional[str] = None
    default_voice_id: Optional[str] = None
    clear: Optional[List[str]] = None


# Max length for the public/channel custom-instructions fragment (#1205).
PUBLIC_CHANNEL_PROMPT_MAX_LEN = 4000


class PublicChannelPrompt(BaseModel):
    """Per-agent custom instructions for public & channel chats (#1205).

    Response for GET, and the stored value echoed back by PUT. `null`/empty
    means unset — a strict no-op for the agent's behavior.
    """
    public_channel_system_prompt: Optional[str] = None


class PublicChannelPromptUpdate(BaseModel):
    """Body for PUT /api/agents/{name}/public-prompt (#1205)."""
    public_channel_system_prompt: Optional[str] = Field(
        default=None, max_length=PUBLIC_CHANNEL_PROMPT_MAX_LEN
    )


# ---------------------------------------------------------------------------
# Fleet Executions (EXEC-022 / Issue #18)
# ---------------------------------------------------------------------------

class FleetExecutionSummary(BaseModel):
    """Lightweight execution row for the Unified Executions Dashboard list.

    Excludes large fields (response, tool_calls, execution_log).
    error_summary is a 200-char truncation for failed-row one-liners.
    """
    id: str
    schedule_id: str
    agent_name: str
    status: str
    started_at: datetime
    completed_at: Optional[datetime] = None
    duration_ms: Optional[int] = None
    message: str
    triggered_by: str
    context_used: Optional[int] = None
    context_max: Optional[int] = None
    cost: Optional[float] = None
    error_summary: Optional[str] = None
    source_user_id: Optional[int] = None
    source_user_email: Optional[str] = None
    source_agent_name: Optional[str] = None
    source_mcp_key_id: Optional[str] = None
    source_mcp_key_name: Optional[str] = None
    model_used: Optional[str] = None
    fan_out_id: Optional[str] = None
    business_status: Optional[str] = None
    validation_execution_id: Optional[str] = None
    # Turn-integrity flags (#2467) — small JSON object; NULL = no evidence
    turn_integrity: Optional[str] = None
    queued_at: Optional[datetime] = None
    # ent#525: `get_fleet_executions` also selects `source_channel`,
    # `source_channel_chat_id` and `loop_id` for the Workspace Work read
    # (`client_portal/work/`), which projects the raw rows itself. They are
    # deliberately NOT fields here — pydantic drops the extra keys — so the
    # operator dashboard's payload gains no channel destination ids
    # (`test_ent525_portal_work.py` pins it).

    class Config:
        from_attributes = True
        json_encoders = {datetime: lambda v: to_utc_iso(v) if v else None}


class FleetExecutionStats(BaseModel):
    """Aggregate stats for the Unified Executions Dashboard stat cards."""
    total: int
    success_count: int
    failed_count: int
    running_count: int
    queued_count: int
    total_cost: float
    success_rate: float
    hours: int  # 0 = all-time
    # #1743: the slice of the above that belongs to a DELETED agent (soft-deleted
    # or purged). Execution rows outlive their agent deliberately — cost is
    # billing truth and a soft-deleted agent is recoverable — but the per-agent
    # surfaces render only live agents, so these totals would otherwise exceed
    # the sum of the tiles by an amount nothing on screen explains. Defaults keep
    # the field additive for any client that predates it.
    deleted_agent_count: int = 0
    deleted_agent_cost: float = 0.0


class ExecutionTimelineSplit(BaseModel):
    """One trigger's share of a time bucket (ent#96).

    `failed` rides alongside `total` deliberately: a stack drawn from totals
    alone hides failures inside the columns, which is exactly what the tile
    reading this must not do.
    """
    total: int
    failed: int


class ExecutionTimelineBucket(BaseModel):
    """One bucket of `GET /api/executions/timeline` (ent#326)."""
    bucket: str
    total: int
    success: int
    failed: int
    cost: float
    # Context-window occupancy summed over the bucket — NOT "tokens consumed".
    # `schedule_executions` has no token columns (`output_tokens` lives only on
    # `chat_messages`, which covers chat turns rather than fleet executions), so
    # the field is named for the quantity it actually holds. A tile labelling
    # this as tokens would be exactly the mislabel ent#326 warns against.
    context_used: int
    # ent#96: present only for `split=trigger`, and then on EVERY bucket —
    # a gap-filled empty hour carries `{}`, so a chart never has to tell
    # "no runs" apart from "field missing".
    by_trigger: Optional[Dict[str, ExecutionTimelineSplit]] = None


class ExecutionTimeline(BaseModel):
    """Bucketed fleet execution rollups for the grid's data tiles (ent#326).

    The time-series sibling of `FleetExecutionStats`: same table, same access
    model, buckets instead of scalars. `hour`/`day` series are gap-filled so a
    chart renders a real zero rather than skipping the interval (#1107).
    """
    group_by: str
    hours: int
    gap_filled: bool
    buckets: List[ExecutionTimelineBucket]
    # ent#96: echoed back so a caller can tell a split response from a plain
    # one without inspecting the buckets.
    split: Optional[str] = None
    # The stack/legend order for `by_trigger`, served by the backend so the
    # tile, its legend and the #1107 Overview chart cannot order the same
    # buckets differently. Includes every catalog bucket, not only the ones
    # present in this window, so the colours a reader learns stay put as
    # traffic comes and goes.
    trigger_order: Optional[List[str]] = None


class EvaluationCreate(BaseModel):
    """Body for a manual/admin evaluation write (ent#206). The graded agent is
    the path `{name}`; the caller is fenced human-admin-only at the router, so
    a graded agent can never write its own grade."""
    execution_id: Optional[str] = None
    archetype: Optional[str] = Field(default=None, max_length=40)
    completion: Optional[bool] = None
    quality: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    checks: Optional[dict] = None
    judge: Optional[dict] = None


class EvaluationResponse(BaseModel):
    id: str
    agent_name: str
    execution_id: Optional[str] = None
    archetype: Optional[str] = None
    completion: Optional[bool] = None
    quality: Optional[float] = None
    checks: Optional[Any] = None
    judge: Optional[Any] = None
    evaluator: str
    created_at: str
    # ent#366 — a one-click Workspace rating carries what was rated and, for a
    # negative one, the person's words. `comment_withheld` says the text exists
    # but was not shown to THIS caller (the rated agent), so a reader can tell
    # "no comment" from "not yours to read".
    target_kind: Optional[str] = None
    target_id: Optional[str] = None
    comment: Optional[str] = None
    comment_withheld: bool = False
    updated_at: Optional[str] = None


class CircuitBreakerConfigUpdate(BaseModel):
    """Body for PUT /api/agents/{name}/circuit-breaker (RELIABILITY-007, #526).

    Per-agent opt-in for the dispatch breaker. Gated again by the global
    DISPATCH_BREAKER_ENABLED master switch — both must be on to engage.
    """
    enabled: bool


class OperatorResumeUpdate(BaseModel):
    """Body for PUT /api/agents/{name}/operator-resume (ent#329).

    Per-agent switch, on by default (abilityai/trinity-enterprise#1108): when
    enabled, answering one of this agent's parked operator-queue items
    dispatches a turn so the agent acts on the answer instead of waiting for a
    next tick it may never have.

    Per-agent rather than per-item deliberately — a dispatch spends money, and an
    agent-declared per-item flag would let the agent make answering costly for
    whoever answers, including an external Workspace client (ent#430 AC #3).

    ent#1102 widens this to the tri-state ``mode``, which is the same switch for
    both wake paths (an answered ask AND the end of a run this agent delegated —
    ``services/wake_policy.py`` is the only reader of either column). Three
    states, not two, because the instance default is ON: "nobody has said" has
    to be distinguishable from "the owner said off", or flipping the default
    silently discards the second.

    ``enabled`` is the ent#329 body and stays accepted — an older client, the
    MCP surface and the current Settings control all send it. It is NOT a
    synonym for ``mode``: ``enabled`` writes the boolean column as before AND
    records the same answer in the tri-state, because a person who moves the
    switch has expressed an opinion either way. Exactly one of the two must be
    present; both, or neither, is a named 422 rather than a silent precedence
    rule nobody can see from the request.
    """

    mode: Optional[Literal["default", "on", "off"]] = None
    enabled: Optional[bool] = None

    @model_validator(mode="after")
    def _exactly_one(self) -> "OperatorResumeUpdate":
        if (self.mode is None) == (self.enabled is None):
            raise ValueError(
                "send exactly one of `mode` ('default' | 'on' | 'off') or the "
                "legacy `enabled` (true | false)"
            )
        return self

    @property
    def wake_override(self) -> Optional[bool]:
        """The tri-state value this body writes: None clears the override."""
        if self.mode is not None:
            return {"default": None, "on": True, "off": False}[self.mode]
        return self.enabled


class MemoryOptOutUpdate(BaseModel):
    """Body for PUT /api/agents/{name}/retrieval-memory (trinity-enterprise#1022).

    Per-agent opt-OUT of retrieval memory. The platform switch
    (``trinity_memory_enabled``, default off) is the deliberate act; this lets
    an owner keep one agent out once the platform is on.
    """
    opt_out: bool


class MemoryFactOut(BaseModel):
    """One retrieval-memory fact as the owner view sees it (trinity-enterprise#1022).

    Never carries the embedding — the owner reads text, provenance and usage.
    """
    id: str
    agent_name: str
    user_email: str
    text: str
    source: str
    execution_id: Optional[str] = None
    updated_by_execution_id: Optional[str] = None
    recall_count: int = 0
    last_recalled_at: Optional[str] = None
    created_at: str
    updated_at: str


class MemoryExtractPreviewRequest(BaseModel):
    """Body for POST /api/agents/{name}/retrieval-memory/extract-preview
    (trinity-enterprise#1027): one exchange, run through the real transcript →
    extract → screen path on whatever would answer for this agent, nothing
    stored. The owner's prompt-tuning tool, and the eval's way to score the
    prompt on the runtime it will actually use."""
    message: str = Field(..., min_length=1, max_length=20000)
    response: Optional[str] = Field(default=None, max_length=20000)
    error: Optional[str] = Field(default=None, max_length=4000)
    status: str = Field(default="success", max_length=32)
    triggered_by: str = Field(default="schedule", max_length=32)
    source_user_email: Optional[str] = Field(default=None, max_length=320)


class MemoryExtractPreviewOut(BaseModel):
    agent_name: str
    subject: str                      # "agent" | "person"
    extractor: str                    # "subscription" | "api_key" — the credential that answered
    model: Optional[str] = None
    subscription: Optional[str] = None
    facts: list[str]
    screened: list[str]
    transcript_chars: int

class MemorySearchRequest(BaseModel):
    """Body for POST /api/agents/{name}/retrieval-memory/search — the agent door
    (trinity-enterprise#1028). The scope is resolved from the execution row by
    the whose-memory rule; the caller never names a person."""
    execution_id: str = Field(..., min_length=1, max_length=200)
    query: str = Field(..., min_length=1, max_length=500)
    k: int = Field(default=10, ge=1, le=50)


class MemorySearchHit(BaseModel):
    """One ranked fact from a search (trinity-enterprise#1028): the text, the
    rendered ``(date, kind of run) text`` line the prompt would carry,
    provenance, and both numbers — ``relevance`` (the cosine the gate saw) and
    ``score`` (relevance × recency, what the order used)."""
    id: str
    text: str
    line: str
    source: str
    execution_id: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    relevance: float
    score: float


class MemorySearchResponse(BaseModel):
    """What the agent door returns: which scope answered and the hits."""
    agent_name: str
    scope: str            # "agent" | "person"
    hits: list[MemorySearchHit]


class PersonMemoryPerson(BaseModel):
    """One person with memory on an agent, as the owner's list shows them
    (trinity-enterprise#962). `user_email` is the verified identity the memory
    is keyed on; `channel*` is what an access request captured, as the channel
    reported it (ent#737), or None. `fact_count` is None when the person's
    scope is the agent scope (the current owner's own turns)."""
    user_email: str
    last_changed_at: Optional[str] = None
    has_notes: bool = False
    has_summary: bool = False
    write_count: int = 0
    fact_count: Optional[int] = 0
    agent_scope: bool = False
    channel: Optional[str] = None
    channel_name: Optional[str] = None
    channel_handle: Optional[str] = None


class PersonMemoryPeople(BaseModel):
    """A page of the people with memory on an agent, newest change first."""
    agent_name: str
    total: int
    offset: int
    limit: int
    people: list[PersonMemoryPerson]


class PersonMemoryWrite(BaseModel):
    """One write to a person's memory (trinity-enterprise#962). `section` is
    which half it changed; `text` is what it left and `previous_text` what
    Undo restores. `undoable` is the latest open write of its section, decided
    server-side. `undone_by` is who undid it — the owner's view only."""
    id: str
    section: Literal["notes", "summary"]
    kind: Literal["scheduled_run", "conversation", "summarizer"]
    execution_id: Optional[str] = None
    schedule_name: Optional[str] = None
    written_at: str
    undone_at: Optional[str] = None
    undone_by: Optional[str] = None
    undone_by_operator: bool = False
    undoable: bool = False
    text: str = ""
    previous_text: str = ""


class PersonMemoryHistory(BaseModel):
    """A page of a person's write history; `next_before` is the cursor for the
    next page (None on the last)."""
    writes: list[PersonMemoryWrite]
    next_before: Optional[str] = None


class PersonMemoryDetail(BaseModel):
    """One person's memory on an agent, for the owner (trinity-enterprise#962)."""
    agent_name: str
    user_email: str
    agent_scope: bool = False
    notes: str = ""
    summary: str = ""
    updated_at: Optional[str] = None
    channel: Optional[str] = None
    channel_name: Optional[str] = None
    channel_handle: Optional[str] = None
    history: PersonMemoryHistory


class PersonMemoryUndoRequest(BaseModel):
    """Whose write it is. The write id alone would do, but the undo primitive is
    keyed on (agent, person, write) — an id from another person is the uniform
    404, never a cross-person revert."""
    user_email: str = Field(..., min_length=1, max_length=320)


class PersonMemoryUndoResult(BaseModel):
    """What Undo did: both sections as they now stand."""
    write_id: str
    notes: str = ""
    summary: str = ""


class MemoryFactEventOut(BaseModel):
    """One row of the retrieval-memory journal (trinity-enterprise#1022).

    What happened to a fact — or to a candidate that never became one — and
    which execution did it: the lineage behind every live fact, and the corpus
    the extraction prompt is tuned against.
    """
    id: str
    agent_name: str
    user_email: str
    fact_id: Optional[str] = None
    op: str
    execution_id: Optional[str] = None
    candidate_text: Optional[str] = None
    previous_text: Optional[str] = None
    neighbour_ids: Optional[str] = None
    score: Optional[float] = None
    actor: Optional[str] = None
    created_at: str


class McpExposedUpdate(BaseModel):
    """Body for PUT /api/agents/{name}/mcp-exposed (#846).

    Per-agent opt-in. When enabled, the Trinity MCP server dynamically registers
    a dedicated ``chat_with_<slug>`` tool for the agent. Execution still runs the
    same access gate — this only publishes a surface.
    """
    enabled: bool


# ---------------------------------------------------------------------------
# Per-agent MCP connector (ent#46; OSS-core since #118)
# ---------------------------------------------------------------------------

class ConnectorConfigUpdate(BaseModel):
    """Body for PUT /api/agents/{name}/connector.

    ``exposed_playbooks=None`` leaves the allow-list unchanged; an explicit list
    sets it; ``expose_all_playbooks=True`` resets it to "all user_invocable".
    """
    enabled: Optional[bool] = None
    exposed_playbooks: Optional[List[str]] = None
    expose_all_playbooks: Optional[bool] = None


class ConnectorClientSnippet(BaseModel):
    """A copy-paste-ready connector config for one AI client."""
    client: str
    label: str
    format: str            # 'shell' | 'json'
    content: str           # the literal block to copy (key pre-embedded)
    note: Optional[str] = None


class ConnectorPlaybook(BaseModel):
    """A playbook exposed by the connector as an MCP tool."""
    name: str
    description: Optional[str] = None
    argument_hint: Optional[str] = None
    automation: Optional[str] = None
    # #1512: True when the playbook declares `script:` — it runs as a script,
    # with no model. A mark only; the file name is not sent to the caller.
    script: bool = False


class McpExternalAccessStatus(BaseModel):
    """Whether off-box clients may reach /mcp, and which tier decided
    (`settings` | `environment` | `default`) — trinity-enterprise#1101."""
    enabled: bool = False
    source: str = "default"


class ConnectorSignIn(BaseModel):
    """Where a person this agent is shared with can sign in from an app
    (trinity-enterprise#1753). `readable` False: it cannot be said right now.
    `opens_browser`: a call without a key to the status's own `mcp_url` gets the
    browser sign-in, so a setup without a key does not work there."""
    addresses: List[str] = Field(default_factory=list)
    readable: bool = True
    opens_browser: bool = False


class ConnectorStatus(BaseModel):
    """Response for GET .../connector (owner view)."""
    agent_name: str
    enabled: bool = False
    exposed_playbooks: Optional[List[str]] = None
    has_key: bool = False
    key_prefix: Optional[str] = None
    mcp_url: Optional[str] = None
    snippets: List[ConnectorClientSnippet] = Field(default_factory=list)
    # #848 inline email auth. When the platform flag is on, an owner can share
    # the agent WITHOUT minting a key: the collaborator connects keyless and
    # signs in by email. `inline_auth_available` mirrors the flag;
    # `keyless_snippets` is the no-key config (empty when the flag is off).
    inline_auth_available: bool = False
    keyless_snippets: List[ConnectorClientSnippet] = Field(default_factory=list)
    # trinity-enterprise#1101: when off, the connection config above does not
    # answer from outside the box — the UI says so instead of offering it.
    external_access: McpExternalAccessStatus = Field(default_factory=McpExternalAccessStatus)
    # None in a build without a sign-in module: the panel then says nothing about it.
    sign_in: Optional[ConnectorSignIn] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class ConnectorKeySecret(BaseModel):
    """Response when minting/regenerating the key — secret returned once."""
    agent_name: str
    api_key: str
    key_prefix: str
    mcp_url: Optional[str] = None
    snippets: List[ConnectorClientSnippet] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# MCP inline email auth (#848) — /api/internal/mcp-auth/*
#
# The MCP server calls these with X-Internal-Secret on behalf of a keyless
# session. The internal secret authenticates the CALLER, never the action: every
# body carries the asserted ``email`` and the backend re-gates each call on that
# email's own access. Nothing here ever returns a credential.
# ---------------------------------------------------------------------------

class McpInlineLoginRequest(BaseModel):
    """Body for POST /api/internal/mcp-auth/request."""
    email: str = Field(..., min_length=3, max_length=254)
    session_id: Optional[str] = Field(default=None, max_length=200)


class McpInlineLoginVerify(BaseModel):
    """Body for POST /api/internal/mcp-auth/verify."""
    email: str = Field(..., min_length=3, max_length=254)
    code: str = Field(..., min_length=1, max_length=32)
    session_id: Optional[str] = Field(default=None, max_length=200)


class McpInlineAgent(BaseModel):
    """One agent a verified email may reach through the connector surface."""
    name: str
    description: Optional[str] = None


class McpInlineVerifyResponse(BaseModel):
    """Response for a SUCCESSFUL verify. Carries no credential of any kind —
    the MCP session binding is the credential and it lives only in the MCP
    server's memory (§7.6: session, not a minted key)."""
    verified: bool = True
    username: Optional[str] = None
    agents: List[McpInlineAgent] = Field(default_factory=list)


class McpInlinePlaybooksRequest(BaseModel):
    """Body for POST /api/internal/mcp-auth/playbooks."""
    email: str = Field(..., min_length=3, max_length=254)
    agent: str = Field(..., min_length=1, max_length=100)


class McpInlineChatRequest(BaseModel):
    """Body for POST /api/internal/mcp-auth/chat."""
    email: str = Field(..., min_length=3, max_length=254)
    agent: str = Field(..., min_length=1, max_length=100)
    message: str = Field(..., min_length=1, max_length=100000)
    idempotency_key: Optional[str] = Field(default=None, max_length=255)


class McpInlineChatResponse(BaseModel):
    """Response for POST /api/internal/mcp-auth/chat."""
    agent: str
    response: str
    execution_id: Optional[str] = None


class McpInlineReceiptRequest(BaseModel):
    """Body for POST /api/internal/mcp-auth/receipt (trinity-enterprise#1412)."""
    email: str = Field(..., min_length=3, max_length=254)
    agent: str = Field(..., min_length=1, max_length=100)
    idempotency_key: str = Field(..., min_length=1, max_length=255)


class ConnectorRunReceipt(BaseModel):
    """Which run a connector call's idempotency claim names
    (trinity-enterprise#1412). ``none`` — no live claim; ``in_flight`` — the
    call is still running; ``completed`` — it answered (a reply, or a receipt
    for a run still going). A read: it never takes a claim or starts a run."""
    state: str
    execution_id: Optional[str] = None


class ConnectorChatAnswer(BaseModel):
    """What the chat route answers a connector key (trinity-enterprise#1681):
    the reply and the run's identity. Built from these named fields, so a field
    a turn's answer gains later stays out until it is named here."""
    run_id: Optional[str] = None
    agent: str
    status: str                       # finished
    response: Optional[str] = None    # the agent's reply
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    message: str


# ---------------------------------------------------------------------------
# Agent MCP key — detection, self-heal & rotation (#1854)
# ---------------------------------------------------------------------------

class AgentMcpKeyStatus(BaseModel):
    """Response for GET /api/agents/{name}/mcp-key (owner view).

    Metadata only — the agent-key plaintext is unrecoverable by design (only its
    SHA-256 hash is stored) and has never been exposed over HTTP.
    """
    agent_name: str
    exists: bool = False
    key_id: Optional[str] = None
    key_prefix: Optional[str] = None
    scope: Optional[str] = None
    created_at: Optional[datetime] = None
    last_used_at: Optional[datetime] = None
    usage_count: int = 0
    # missing | env_absent | env_mismatch | never_used | stale | active | exempt
    health: str = "missing"
    health_detail: Optional[str] = None
    rotatable: bool = True


class AgentMcpKeyVerifyEntry(BaseModel):
    """One `.mcp.json` server entry as the CONTAINER reports it.

    Carries no secret: the bearer token is hashed inside the container and only
    the resolved key's public metadata (scope / prefix / bound agent) appears
    here.
    """
    server_name: str
    # ok | foreign_user_key | foreign_ops_key | foreign_ops_write_key | foreign_agent_key | unknown_key
    verdict: str
    key_scope: Optional[str] = None
    key_prefix: Optional[str] = None
    key_agent_name: Optional[str] = None


class AgentMcpKeyVerifyResult(BaseModel):
    """Response for POST /api/agents/{name}/mcp-key/verify — container truth."""
    agent_name: str
    # ok | foreign_user_key | foreign_ops_key | foreign_ops_write_key | foreign_agent_key | unknown_key | not_configured
    # | shadow_entry | unavailable
    verdict: str
    message: Optional[str] = None
    entries: List[AgentMcpKeyVerifyEntry] = Field(default_factory=list)


class AgentMcpKeyRegenerateResult(BaseModel):
    """Response for POST /api/agents/{name}/mcp-key/regenerate.

    Deliberately carries **no plaintext**. Nobody outside the container has any
    use for an agent key — it is minted, baked into ``Config.Env``, and read by
    the agent — so returning it would add a credential-exfiltration primitive on
    an owner-reachable route and buy nothing.
    """
    agent_name: str
    key_id: str
    key_prefix: str
    delivery: str            # recreated | db_only
    superseded_deleted: int = 0
    children_repointed: int = 0
    message: Optional[str] = None


class VoiceRepliesUpdate(BaseModel):
    """Body for PUT /api/agents/{name}/voice-replies (epic #24 / #25; v2 ent#117).

    Partial update. Agent-level fields (from the Settings surface): ``enabled`` +
    ``voice_id`` — when both are present they set the agent-level capability
    (voice id is an ElevenLabs voice id; may be omitted to fall back to the platform
    default). ``channels`` (from the channel panels) is a partial map of
    ``{telegram|slack|whatsapp: bool}`` per-channel voice-allowed flags. At least
    one of ``enabled`` / ``channels`` should be provided.
    """
    enabled: Optional[bool] = None
    voice_id: Optional[str] = None
    channels: Optional[Dict[str, bool]] = None

    @field_validator("voice_id")
    @classmethod
    def _strip_voice_id(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        return v or None

    @field_validator("channels")
    @classmethod
    def _validate_channels(cls, v: Optional[Dict[str, bool]]) -> Optional[Dict[str, bool]]:
        if v is None:
            return None
        allowed = {"telegram", "slack", "whatsapp"}
        unknown = set(v) - allowed
        if unknown:
            raise ValueError(f"unknown channel(s): {', '.join(sorted(unknown))}")
        return v


class PublicChannelModelUpdate(BaseModel):
    """Body for PUT /api/agents/{name}/public-channel-model (#894).

    ``model`` is the Claude model id to use for public-facing channels (public
    link, Slack/Telegram/WhatsApp, x402). ``None`` or empty string clears the
    override so the agent inherits the platform default.
    """
    model: Optional[str] = None


class ExecutionResultEnvelope(BaseModel):
    """Body for POST /api/agents/{name}/executions/{id}/result (#1083).

    The typed terminal an agent POSTs back after a fire-and-forget turn. The
    backend does NOT re-classify — ``status``/``error_code`` are authoritative
    and flow straight into ``TaskExecutionService.apply_result``. ``metadata``
    carries the same shape the synchronous ``/api/task`` response does (cost_usd,
    context_window, token counts, compact_events, session_id).

    ``status`` is free-form ``str`` (not an enum) for forward-compatibility: the
    backend maps ``success``→SUCCESS, ``cancelled``→CANCELLED (#679), and every
    other value (incl. an unknown future status) →FAILED.

    Field caps bound abuse from a buggy/compromised agent while staying well
    above a legitimate large transcript (the sync path already accepts these):
    enforced in the router after parse so the failure is a clean 413, not a
    Pydantic 422 (the agent's retry logic special-cases status codes).
    """
    status: str = Field(..., description="'success', 'failed', or 'cancelled'")
    response: Optional[str] = None
    error: Optional[str] = None
    error_code: Optional[str] = None
    terminal_reason: Optional[str] = None  # completed|max_duration|stall_no_output|auth|empty_result|cancelled
    metadata: Optional[Dict] = None
    execution_log: Optional[List] = None
    session_id: Optional[str] = None
    # #2434: agent-supplied and previously unbounded — it arrives on the #1083
    # async result callback (`routers/agents.py`), the one duration on this
    # surface a caller chooses rather than the backend measuring. Today it lands
    # only in JSON (the activity `details` blob and the #1578 event payload):
    # `schedule_executions.duration_ms` is recomputed from `started_at`, and the
    # `execution_time_ms` int4 columns (`chat_messages`,
    # `agent_session_messages`) are written from the backend's own in-request
    # measurement, never from this field. So this is a boundary check, not a
    # live overflow path: it is bounded HERE, at the contract, so a future
    # writer that does persist it inherits the guarantee instead of rediscovering
    # the int4 ceiling in production. A bad value is a clean 422.
    execution_time_ms: Optional[int] = Field(None, ge=0, le=2**31 - 1)
    # #3589: the instant the producer says the turn ended, when it has one.
    # The writers (`update_execution_status`, `complete_activity`) measure
    # `duration_ms` to it instead of to the write time: the #2944 watchdog
    # claim fills it from the agent's `retained_at` (≥ 180 s + up to a cleanup
    # cycle before the write), and the #1083 callback arrives late the same
    # way (retried to the lease deadline, re-sent by the startup sweep) once
    # the agent stamps it. Normalized in the writer — naive → UTC, never in
    # the future. Absent (every current agent image) → the writer stamps now.
    completed_at: Optional[datetime] = None


# =============================================================================
# Pull / work-stealing coordination (#1081 Phase 1 — DARK)
# =============================================================================

# The pinned typed terminal-reason taxonomy (MESSAGE_ENVELOPE_SCHEMA.md §4):
# the TaskExecutionErrorCode code-enum values plus the two contract additions
# (OOM, MAX_TURNS). Lower-case, matching the code enum's string values.
_PULL_ERROR_CODES = frozenset({
    "timeout", "capacity", "auth", "billing", "agent_error", "network",
    "circuit_open", "reconciled", "lease_expired", "oom", "max_turns",
    "model_unsupported",  # #3012 — the agent's model-rejection 400
    "turn_refused",  # ent#926 — a runtime that cannot scope the turn refused it
    "turn_check_unavailable",  # ent#978 — the agent could not ask whose turn it is
    "model_source_refused",  # ent#1597 — a managed model source refused the call
})
# reply.status value set (MESSAGE_ENVELOPE_SCHEMA §2.4/§4; `cancelled` per the
# live #1083 3-way map — OPEN-1).
_PULL_RESULT_STATUSES = frozenset({"success", "failed", "cancelled"})


class PullTaskResultRequest(BaseModel):
    """Body for ``POST /api/internal/tasks/{id}/result`` (#1081 Phase 1, DARK).

    The ``reply`` payload per ``MESSAGE_ENVELOPE_SCHEMA.md`` §3.3 (which cites
    §2.4) plus the ``claim_token`` the worker received from the §3.1 claim
    response. The token is validated INSIDE the atomic CAS terminal write
    (``db/schedules.py`` ``update_execution_status(claim_token=…)``) — a
    stale / duplicate / wrong-token POST can never clobber a terminal row
    (#1082 status-as-projection). ``status`` + ``error_code`` are the pinned
    typed taxonomy (§4); unknown values are rejected at the boundary (422).
    """
    claim_token: str = Field(..., min_length=1, description="Token from the §3.1 claim response")
    status: str = Field(..., description="'success' | 'failed' | 'cancelled' (§2.4/§4)")
    content: Optional[str] = Field(None, description="Result text (§2.4 reply.content)")
    error_code: Optional[str] = Field(None, description="Typed failure class (§4); required on failed")
    cost: Optional[float] = None
    tokens: Optional[int] = None
    session_id: Optional[str] = None
    execution_log: Optional[List] = None
    metadata: Optional[Dict] = None

    @field_validator("status")
    @classmethod
    def _check_status(cls, v: str) -> str:
        if v not in _PULL_RESULT_STATUSES:
            raise ValueError(
                f"status must be one of {sorted(_PULL_RESULT_STATUSES)} "
                "(MESSAGE_ENVELOPE_SCHEMA §2.4/§4)"
            )
        return v

    @field_validator("error_code")
    @classmethod
    def _check_error_code(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        norm = v.strip().lower()
        if norm not in _PULL_ERROR_CODES:
            raise ValueError(
                f"error_code must be one of {sorted(_PULL_ERROR_CODES)} "
                "(MESSAGE_ENVELOPE_SCHEMA §4)"
            )
        return norm


# =============================================================================
# Soft-Delete Admin Recovery (#834 Phase 1c)
# =============================================================================

class SoftDeletedAgent(BaseModel):
    """Response item for GET /api/admin/soft-deleted/agents."""
    agent_name: str
    owner_id: int
    created_at: str
    deleted_at: str
    # When the retention sweep would hard-purge this row (None when
    # the retention setting is 0 = disabled).
    purge_eta: Optional[str]


class SoftDeletedSchedule(BaseModel):
    """Response item for GET /api/admin/soft-deleted/schedules."""
    id: str
    agent_name: str
    name: str
    cron_expression: str
    message: str
    owner_id: int
    enabled: bool
    deleted_at: str
    purge_eta: Optional[str]


# =============================================================================
# Schedule Analytics (#868)
# =============================================================================
#
# Per-schedule distributions over `schedule_executions`. Per-agent rollup
# and per-chat-session analytics deferred to #18 and a follow-up issue
# respectively — see #868 issue body "Out of Scope" section for the
# decision context.


class DurationPercentiles(BaseModel):
    """Duration percentiles in milliseconds. All null when the schedule
    has fewer than 1 successful execution in the window."""
    p50: Optional[int] = None
    p95: Optional[int] = None
    p99: Optional[int] = None


class CostTotals(BaseModel):
    """Cost totals in USD for the analytics window."""
    total: float = 0.0


class ToolCallEntry(BaseModel):
    """One row of the top-N tool-call distribution."""
    name: str
    total_duration_ms: int


class ToolCallSummary(BaseModel):
    """Tool-call distribution weighted by total wall time per tool.

    Top-N is intentionally weighted by `sum(duration_ms)` rather than
    raw count — raw count is dominated by `Read` / `Bash` on every
    agent and has low signal-to-noise. Locked by /autoplan strategy
    finding #6.
    """
    top: List[ToolCallEntry] = []
    total_calls: int = 0


class TimelineEntry(BaseModel):
    """One UTC-day bucket on the analytics timeline. Zero-filled for
    days that had no executions (Python-side gap fill) so chart
    libraries render a continuous x-axis."""
    date: str
    success: int
    failed: int
    cost: float


class ScheduleAnalyticsResponse(BaseModel):
    """Response envelope for GET /api/agents/{name}/schedules/{schedule_id}/analytics.

    `sampled` reports whether the percentile / tool-call pool was
    capped (currently 5000 newest success rows). Counts and timeline
    are always unsampled. UTC day boundaries.
    """
    window_hours: int
    total_executions: int
    success_count: int
    failed_count: int
    cancelled_count: int
    # Over finished runs; None when none has finished (#5127).
    success_rate: Optional[float] = None
    duration_ms: DurationPercentiles
    cost: CostTotals
    tool_calls: ToolCallSummary
    timeline: List[TimelineEntry]
    sampled: bool = False
    sample_size: int = 0


# ---------------------------------------------------------------------------
# Agent-scoped Overview analytics (#1107) — generalises the #868 per-schedule
# analytics to agent scope with a `triggered_by` type breakdown. Backs the
# Agent Detail "Overview" trend charts.
# ---------------------------------------------------------------------------


class DurationStats(BaseModel):
    """Overall duration stats for the window (milliseconds). `avg` is the
    SQL mean over the *full* success rowset; `p95` is computed over the
    newest capped pool. Both null when the agent has no successful runs
    with a duration in the window."""
    avg: Optional[int] = None
    p95: Optional[int] = None


class AgentTypeTotal(BaseModel):
    """Per-bucket execution total for the window. `bucket` is a user-facing
    grouping of the raw `triggered_by` values (Chat/Tasks, MCP, Channels,
    Public, Scheduled, Agent-to-agent, Voice, Other)."""
    bucket: str
    total: int


class AgentAnalyticsTimelinePoint(BaseModel):
    """One UTC-day bucket for the Overview charts. `success_rate`,
    `duration_avg_ms`, and `context_avg` are null on days with no
    qualifying rows so the chart renders a gap rather than a false zero.
    `by_type` maps present buckets → that day's count (drives the stacked
    bars)."""
    date: str
    total: int
    success: int
    failed: int
    success_rate: Optional[float] = None
    duration_avg_ms: Optional[int] = None
    context_avg: Optional[int] = None
    # Share of each run's own context window, averaged (0-100); null when no
    # run that day recorded a window (trinity-enterprise#1317).
    context_pct_avg: Optional[int] = None
    by_type: Dict[str, int] = {}


class AgentAnalyticsResponse(BaseModel):
    """Response envelope for GET /api/agents/{name}/analytics (#1107).

    Deterministic, DB-sourced agent activity over a rolling window.
    `by_type` groups raw `triggered_by` into user-facing buckets (with an
    "Other" catch-all so a new trigger type never silently vanishes);
    `buckets` is the ordered legend / stack order for the chart.
    `success_rate` is terminal-based (success / (success + failed)).
    `sampled` reports whether the p95 pool was capped — `avg` is always
    full-set, never sampled. UTC day boundaries.
    """
    window_hours: int
    total_executions: int
    success_count: int
    failed_count: int
    success_rate: float
    duration_ms: DurationStats
    context_avg: Optional[int] = None
    context_pct_avg: Optional[int] = None
    by_type: List[AgentTypeTotal] = []
    buckets: List[str] = []
    timeline: List[AgentAnalyticsTimelinePoint] = []
    sampled: bool = False
    sample_size: int = 0


class ScheduleSummaryRow(BaseModel):
    """One per-schedule performance rollup (#1115).

    `success_rate` is terminal-based (success / (success + failed [incl.
    `error`])) and `None` when there were zero terminal runs in the window —
    the UI renders `—`, not a false 0%. `avg_duration_ms` / `context_avg` are
    `None` when nothing measurable ran. A zero-run schedule still appears
    (all counts 0, rates `None`).
    """
    schedule_id: str
    name: str
    command: str = ""
    cron_expression: str
    enabled: bool
    total_executions: int
    success_count: int
    failed_count: int
    cancelled_count: int
    success_rate: Optional[float] = None
    avg_duration_ms: Optional[int] = None
    cost_total: float
    context_avg: Optional[int] = None
    tool_call_total: int
    last_run_at: Optional[str] = None
    last_run_status: Optional[str] = None


class AgentSchedulesSummaryResponse(BaseModel):
    """Response envelope for GET /api/agents/{name}/schedules/analytics-summary (#1115).

    One compact rollup row per non-deleted schedule for the window — consumed
    by BOTH the Overview "Schedules performance" section and the Schedules-tab
    inline stats from a single call (no N per-schedule round-trips).
    `tool_calls_sampled` flags when the agent-wide tool-call parse pool was
    capped. UTC window via `iso_cutoff`.
    """
    window_hours: int
    schedule_count: int
    tool_calls_sampled: bool = False
    schedules: List[ScheduleSummaryRow] = []


# =============================================================================
# Agent Compatibility Validation (#668)
# =============================================================================

class CompatibilityCheck(BaseModel):
    """Result of a single compatibility check (one row from the spec catalog).

    `status` is the check outcome: "pass" (compliant), "fail" (issue found), or
    "skipped" (not evaluated — e.g. AI checks with no API key, or a check that
    doesn't apply to this agent's runtime). `severity` is the catalog severity
    (hard | soft | info); AI-evaluated checks are capped at SOFT since their
    verdict is non-deterministic (HARD is reserved for deterministic STATIC
    checks). `detail` carries safe, redacted specifics (line numbers, patterns)
    — never a secret value.
    """
    check_id: str  # "F-001", "S-003", "C-002", ...
    category: str  # human-readable category name
    severity: str  # "hard" | "soft" | "info"
    type: str  # "static" | "ai"
    status: str  # "pass" | "fail" | "skipped"
    message: str
    auto_fixable: bool = False
    explanation: Optional[str] = None  # AI rationale / extra context (markdown)
    confidence: Optional[float] = None  # AI confidence 0..1 (None for STATIC)
    detail: Optional[Dict] = None  # redacted specifics (location, pattern)
    skip_reason: Optional[str] = None  # why a check was skipped


class CompatibilityReport(BaseModel):
    """Aggregate compatibility report for one agent (#668).

    `overall_status`: "compatible" (no hard/soft failures), "issues" (≥1
    hard/soft failure), or "unavailable" (couldn't read the workspace — e.g.
    agent stopped, collector failure). `container_running` distinguishes the
    degraded-stopped case from a genuine clean result. `ai_ran_at` is the
    timestamp of the last AI evaluation (None if never run) so the UI can show
    staleness and a re-run affordance.
    """
    agent_name: str
    container_running: bool
    overall_status: str  # "compatible" | "issues" | "unavailable"
    runtime: Optional[str] = None  # agent runtime (claude | gemini | codex)
    checks: List[CompatibilityCheck] = []
    hard_count: int = 0
    soft_count: int = 0
    info_count: int = 0
    ai_ran_at: Optional[str] = None
    static_ran_at: Optional[str] = None
    message: Optional[str] = None  # human note for the unavailable case


class CompatibilityFixRequest(BaseModel):
    """Request to auto-fix a single correctable compatibility check (#668)."""
    check_id: str


class CompatibilityFixResponse(BaseModel):
    """Result of an auto-fix attempt (#668).

    `uncommitted` is always true on success: the fix edits the in-container
    `.gitignore` only — committing/pushing is the agent's own git-sync job, so
    the change is not yet on GitHub until the next sync.
    """
    check_id: str
    fixed: bool
    message: str
    uncommitted: bool = True


# =============================================================================
# Router-relocated request/response models (#654, INV-14)
# Each section below was moved verbatim from its router so Pydantic models
# live in one place (Architectural Invariant #14). One exception remains in
# routers/canary.py (RunCycleRequest) — see test_models_centralized.py.
# =============================================================================


# =============================================================================
# Agent Files Models (routers/agent_files.py)
# =============================================================================


class FileUpdateRequest(BaseModel):
    """Request body for file updates."""
    content: str


class MetricStatusValueInput(BaseModel):
    """One allowed value of a `status` metric, as the declaration form sends it."""
    model_config = ConfigDict(extra="forbid")
    value: Optional[str] = Field(None, max_length=200)
    color: Optional[str] = Field(None, max_length=32)
    label: Optional[str] = Field(None, max_length=400)


class MetricDeclarationRequest(BaseModel):
    """A metric declared or edited from the UI (trinity-enterprise#1006).

    Becomes one `template.yaml` `metrics:` entry. Bounds here only stop absurd
    payloads; the real rules are `template_metrics`' and come back as named,
    per-field errors. `base_hash` is the template hash the editor read
    returned: a write against a file that has changed since is refused.
    """
    model_config = ConfigDict(extra="forbid")
    base_hash: str = Field(..., min_length=64, max_length=64)
    name: str = Field(..., max_length=200)
    type: str = Field(..., max_length=64)
    label: Optional[str] = Field(None, max_length=400)
    description: Optional[str] = Field(None, max_length=2000)
    unit: Optional[str] = Field(None, max_length=100)
    cadence: Optional[str] = Field(None, max_length=64)
    direction: Optional[str] = Field(None, max_length=32)
    aggregation: Optional[str] = Field(None, max_length=32)
    values: Optional[List[MetricStatusValueInput]] = Field(None, max_length=100)
    dimensions: Optional[List[str]] = Field(None, max_length=50)
    warning_threshold: Optional[float] = None
    critical_threshold: Optional[float] = None
    recorded_by: Optional[str] = Field(None, max_length=200)


class CreateFolderRequest(BaseModel):
    """Request body for folder creation."""
    path: str


# =============================================================================
# Agent Rename Models (routers/agent_rename.py)
# =============================================================================


class RenameAgentRequest(BaseModel):
    """Request body for agent rename."""
    new_name: str


# =============================================================================
# Agent Ssh Models (routers/agent_ssh.py)
# =============================================================================


class SshAccessRequest(BaseModel):
    """Request body for SSH access (key-based only; #1615 removed password auth)."""
    ttl_hours: float = 4.0
    auth_method: str = "key"  # only "key" is supported (password auth removed, #1615)
    public_key: Optional[str] = None  # Required — client-supplied OpenSSH public key


# =============================================================================
# Agents Models (routers/agents.py)
# =============================================================================


# trinity-enterprise#620: the per-execution activity the Workspace Work card
# shows. Bounds are enforced HERE, not trusted from the agent: the payload is
# agent-authored and is later rendered to people, so every string is capped
# and every id shape-checked. Anything over the caps 422s the whole beat —
# the 30s monitor stays authoritative for liveness (#307), so a refused beat
# costs a card line, never a health verdict.
HEARTBEAT_ACTIVITY_MAX_EXECUTIONS = 20
HEARTBEAT_ACTIVITY_SUMMARY_MAX = 120
HEARTBEAT_ACTIVITY_TOOL_MAX = 64
_HEARTBEAT_EXECUTION_ID_RE = r"^[A-Za-z0-9_\-]{1,128}$"


class HeartbeatExecutionActivity(BaseModel):
    """What ONE running execution is doing right now (trinity-enterprise#620).

    `tool` is the agent's display name for the tool (`Read`, `Bash`,
    `mcp:trinity`, `Task:explore`) — `None` between tools ("Thinking");
    `summary` is the agent's bounded human summary of the input (a shortened
    path, a quoted pattern, the head of a command), never the raw input.
    """
    model_config = ConfigDict(extra="forbid")

    execution_id: str = Field(pattern=_HEARTBEAT_EXECUTION_ID_RE)
    tool: Optional[str] = Field(default=None, max_length=HEARTBEAT_ACTIVITY_TOOL_MAX)
    summary: Optional[str] = Field(default=None, max_length=HEARTBEAT_ACTIVITY_SUMMARY_MAX)
    since: Optional[str] = Field(default=None, max_length=40)


class HeartbeatPayload(BaseModel):
    """Lightweight liveness payload POSTed by the agent every ~5s."""
    memory_mb: Optional[float] = None
    active_executions: Optional[int] = None
    uptime_s: Optional[float] = None
    # trinity-enterprise#620 — optional so a pre-#620 image's beat still lands.
    executions: Optional[List[HeartbeatExecutionActivity]] = Field(
        default=None, max_length=HEARTBEAT_ACTIVITY_MAX_EXECUTIONS
    )


# =============================================================================
# Guardrail Event Models (routers/guardrail_events.py, trinity-enterprise#165)
# =============================================================================


class GuardrailEventBatch(BaseModel):
    """The forwarder's envelope. Only the ENVELOPE is validated here: each event
    is validated on its own by the service (one bad event never fails a batch),
    so `events` is a plain list. Unknown top-level keys are ignored, and a newer
    `schema` number is read event by event rather than refused (version skew).
    """
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    schema_version: StrictInt = Field(alias="schema", ge=1)
    runtime: Optional[str] = Field(default=None, max_length=64)
    events: List[Any]
    dropped: StrictInt = Field(default=0, ge=0, le=1_000_000_000)


class GuardrailEventIngestResponse(BaseModel):
    accepted: int
    duplicates: int
    rejected: int


class GuardrailReportingState(BaseModel):
    """`never` | `reporting` | `stale` — so "no events" is never mistaken for
    "not reporting". `first_report_at` is the coverage start (ISO-8601 UTC,
    `Z`): events before it were never reported, so history before it is not
    "clean". Null exactly when `state` is `never`."""
    state: str
    last_report_at: Optional[str] = None
    first_report_at: Optional[str] = None
    runtime: Optional[str] = None
    dropped_total: int = 0


class GuardrailEventItem(BaseModel):
    event_id: str
    occurred_at: str
    received_at: str
    kind: str
    hook: str
    tool: Optional[str] = None
    code: Optional[str] = None
    execution_id: Optional[str] = None
    details: Dict[str, Any] = Field(default_factory=dict)


class GuardrailEventsPage(BaseModel):
    events: List[GuardrailEventItem]
    next_cursor: Optional[str] = None
    reporting: GuardrailReportingState


class GuardrailStatsAgent(BaseModel):
    """One agent in the fleet read. `coverage` is `no_hooks` | `never` |
    `stale` | `reporting`: an agent with no events is still listed, so silence
    is visible."""
    agent_name: str
    runtime: Optional[str] = None
    coverage: str
    events: int
    by_kind: Dict[str, int] = Field(default_factory=dict)
    reporting: GuardrailReportingState
    # The system agent never reports by design (#1816); the UI words it so.
    system: bool = False


class GuardrailStatsResponse(BaseModel):
    """`GET /api/ops/guardrail-stats` (trinity-enterprise#165 S4)."""
    hours: int
    since: str
    events: int
    by_kind: Dict[str, int] = Field(default_factory=dict)
    coverage: Dict[str, int] = Field(default_factory=dict)
    agents: List[GuardrailStatsAgent]


# =============================================================================
# Audit Log Models (routers/audit_log.py)
# =============================================================================


class AuditLogEntry(BaseModel):
    """Single audit log row as returned to API clients."""

    id: int
    event_id: str
    event_type: str
    event_action: str
    actor_type: str
    actor_id: Optional[str] = None
    actor_email: Optional[str] = None
    actor_ip: Optional[str] = None
    mcp_key_id: Optional[str] = None
    mcp_key_name: Optional[str] = None
    mcp_scope: Optional[str] = None
    target_type: Optional[str] = None
    target_id: Optional[str] = None
    timestamp: str
    details: Optional[dict] = None
    request_id: Optional[str] = None
    source: str
    endpoint: Optional[str] = None
    previous_hash: Optional[str] = None
    entry_hash: Optional[str] = None
    created_at: Optional[str] = None


class AuditLogListResponse(BaseModel):
    """Paginated list response."""

    entries: List[AuditLogEntry]
    total: int
    limit: int
    offset: int


class AuditLogStatsResponse(BaseModel):
    """Aggregate counts."""

    total: int
    by_event_type: dict = Field(default_factory=dict)
    by_actor_type: dict = Field(default_factory=dict)


class AuditHeatmapCell(BaseModel):
    """Single populated bucket in the 7×24 dow×hour heatmap."""

    dow: int = Field(..., ge=0, le=6, description="Weekday (0=Sunday)")
    hour: int = Field(..., ge=0, le=23, description="Hour 0–23 UTC")
    count: int = Field(..., ge=0)


class AuditHeatmapResponse(BaseModel):
    """Sparse 7×24 dow×hour heatmap. Zero-count cells omitted."""

    cells: List[AuditHeatmapCell]
    total: int
    max_count: int


class AuditCalendarDay(BaseModel):
    """Single populated day in the calendar heatmap."""

    date: str = Field(..., description="UTC date, ISO 'YYYY-MM-DD'")
    count: int = Field(..., ge=0)


class AuditCalendarResponse(BaseModel):
    """Sparse per-day calendar heatmap (GitHub-style). Quiet days omitted."""

    days: List[AuditCalendarDay]
    total: int
    max_count: int


class AuditVerifyResponse(BaseModel):
    """Hash chain verification result."""

    # TRI-STATE (#1984). True = verified intact, False = mismatch/tampering,
    # None = UNVERIFIABLE (nothing in the range carried a hash). It was a plain
    # `bool`, so "no integrity data exists" was indistinguishable from
    # "verified" — and that is the default state of every install which never
    # enabled hashing.
    valid: Optional[bool] = None
    # verified | verified_partial | tampered | unverifiable | empty_range
    status: str = "unverifiable"
    checked: int = 0
    # Entries skipped for carrying no hash. Non-zero alongside
    # `verified_partial` marks the permanent unhashed prefix of a chain that
    # was enabled midway.
    skipped_unhashed: int = 0
    total_in_range: int = 0
    hash_chain_enabled: bool = False
    first_invalid_id: Optional[int] = None


# =============================================================================
# Avatar Models (routers/avatar.py)
# =============================================================================


class AvatarGenerateRequest(BaseModel):
    identity_prompt: str


# =============================================================================
# Canary Models (routers/canary.py)
# =============================================================================


class CanaryViolation(BaseModel):
    """Single canary_violations row as returned to API clients."""

    id: int
    invariant_id: str
    tier: str
    severity: str
    snapshot_time: str
    observed_state: dict = Field(default_factory=dict)
    signal_query: Optional[str] = None
    created_at: Optional[str] = None


class CanaryViolationListResponse(BaseModel):
    """Paginated list response."""

    violations: List[CanaryViolation]
    total: int
    limit: int
    offset: int


class CanaryStatsResponse(BaseModel):
    """Aggregate violation counts for dashboard tiles."""

    total: int
    by_invariant: dict = Field(default_factory=dict)
    by_severity: dict = Field(default_factory=dict)


class CycleViolation(BaseModel):
    """One violation persisted during a run-cycle call."""

    id: int
    invariant_id: str
    tier: str
    severity: str
    snapshot_time: str
    observed_state: dict
    signal_query: Optional[str] = None


class CycleTransition(BaseModel):
    """A green→red transition this cycle **delivered an alert for**.

    `CanaryService` delivered exactly one Slack webhook message per entry,
    mapping severity to the message styling. Surfaced here so the run-cycle
    response mirrors what the service actually sent.

    Since #1897 an entry means *notified*, not merely *detected*: a
    transition whose webhook POST was rejected appears in
    `RunCycleResponse.undelivered_invariant_ids` instead and is retried on
    a later cycle while the invariant stays red. Conversely an entry here
    may be a retry that finally landed, whose flip was detected on an
    earlier cycle.
    """

    invariant_id: str
    severity: str
    violations_in_cycle: int
    previous_violation_at: Optional[str] = Field(
        None,
        description=(
            "snapshot_time of the most recent prior violation for this "
            "invariant; null if the invariant has never violated before."
        ),
    )


class RunCycleResponse(BaseModel):
    """Result of one canary cycle."""

    snapshot_time: str
    cycle_duration_ms: int
    # Invariants this cycle attempted (= the request's `invariants` filter,
    # or all registered ids if unfiltered). Whether each one *fired* is
    # surfaced via `violations` and `transitions`. Sources that were down
    # this cycle are listed in `sources_unavailable` — invariants that
    # depend on them returned no violations regardless of state.
    checks_run: List[str]
    sources_unavailable: List[str]
    violations: List[CycleViolation]
    transitions: List[CycleTransition]
    undelivered_invariant_ids: List[str] = Field(
        default_factory=list,
        description=(
            "Invariants this cycle tried to alert on and could not deliver — "
            "a rejected webhook, a raised emit, or a retry held off by the "
            "per-interval floor (#1897). Disjoint from `transitions`, which "
            "since #1897 lists only what was actually sent; without this "
            "field a webhook outage would render as zero transitions, which "
            "is indistinguishable from a green cycle. Each entry is retried "
            "on a later cycle while its invariant stays red."
        ),
    )


class CanaryStatusResponse(BaseModel):
    """Run-state of the canary harness (#2217) — `GET /api/canary/status`.

    Answers the "is the harness actually running" question that a disabled
    canary (zero violations, byte-identical to a clean fleet) otherwise hides.
    Plain fields only — no canary-lib symbols — so this lives in models.py
    rather than following the `RunCycleRequest` in-router exception (Inv #14).
    """

    enabled: bool = Field(
        ...,
        description="CANARY_ENABLED is 1/true/yes/on (any case). Answers the disabled case; "
        "default-OFF is the normal state for most installs.",
    )
    status: str = Field(
        ...,
        description=(
            "Derived liveness: 'disabled' (never an alarm, Redis never read), "
            "'unknown' (enabled but no readable cursor — fail-open, never an "
            "alarm), 'stale' (enabled, cursor older than stale_after_seconds — "
            "the incident case), or 'healthy'."
        ),
    )
    last_cycle_at: Optional[str] = Field(
        None,
        description=(
            "ISO-Z from the shared canary:last_cycle_at cursor — the "
            "collection-START instant of the last cycle the leader completed "
            "(lags real completion by up to one cycle's duration). null = no "
            "cycle recorded yet / cursor unreadable / disabled."
        ),
    )
    seconds_since_last_cycle: Optional[int] = Field(
        None,
        description="Age of last_cycle_at, clamped max(0, int(age)) so clock "
        "skew never yields a negative int; null when unknown/disabled.",
    )
    interval_seconds: int = Field(
        ..., description="Scheduled cycle interval (CANARY_INTERVAL_SECONDS, 300 default)."
    )
    stale_after_seconds: int = Field(
        ...,
        description=(
            "The staleness bound: _max_failover_seconds + _MAX_CYCLE_LEASE_SECONDS "
            "(≈1680s at defaults) — provably above both the leader-failover window "
            "and a maxed-out-but-healthy cycle. Explicit + testable."
        ),
    )
    alert_sink_configured: bool = Field(
        ...,
        description=(
            "Whether CANARY_SLACK_WEBHOOK_URL is set. A cycling canary with no "
            "sink persists violations but pushes nothing — surfaced separately "
            "from `status` (liveness and can-it-alert are orthogonal facts)."
        ),
    )
    redis_available: Optional[bool] = Field(
        None,
        description="Whether the cursor read succeeded (distinguishes Redis "
        "down from just-booted); null when not consulted (disabled).",
    )


# =============================================================================
# Event Subscriptions Models (routers/event_subscriptions.py)
# =============================================================================


# #3104: the payload reaches subscriber prompts via {{payload.*}}; bound it.
EVENT_PAYLOAD_MAX_BYTES = 64 * 1024


class EmitEventRequest(BaseModel):
    """Request body for emitting an event."""
    event_type: str  # Namespaced event type (e.g., "prediction.resolved")
    payload: Optional[dict] = None  # Structured data

    @field_validator("payload")
    @classmethod
    def _bound_payload(cls, v):
        if v is not None:
            import json
            # UTF-8 bytes: ASCII escapes would count "é" as 6 and reject valid payloads.
            size = len(json.dumps(v, ensure_ascii=False, default=str).encode("utf-8"))
            if size > EVENT_PAYLOAD_MAX_BYTES:
                raise ValueError(
                    f"payload is {size} bytes serialized; max {EVENT_PAYLOAD_MAX_BYTES}"
                )
        return v


# =============================================================================
# Fan Out Models (routers/fan_out.py)
# =============================================================================


TASK_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


MAX_TASKS = 50


MAX_CONCURRENCY = 10


class FanOutTask(BaseModel):
    """A single task in a fan-out request."""
    id: str
    message: str = Field(..., min_length=1, max_length=100_000)

    @field_validator("id")
    @classmethod
    def validate_task_id(cls, v: str) -> str:
        if not TASK_ID_RE.match(v):
            raise ValueError(
                f"Task ID must be 1-64 alphanumeric characters, hyphens, or underscores: '{v}'"
            )
        return v


class FanOutRequest(BaseModel):
    """Request model for fan-out parallel task execution."""
    tasks: List[FanOutTask]
    agent: str = "self"
    # Optional deadline on WAITING for the batch (#2524) — reaching it returns
    # `deadline_exceeded` without stopping the subtasks. When None, the wait
    # covers the whole batch: ceil(N / concurrency) × the agent's
    # execution_timeout_seconds (TIMEOUT-001), plus a buffer.
    timeout_seconds: Optional[int] = None
    max_concurrency: int = 3
    policy: str = "best-effort"
    model: Optional[str] = None
    system_prompt: Optional[str] = None
    allowed_tools: Optional[List[str]] = None
    # #2524: return `{fan_out_id, status="accepted"}` immediately, without
    # holding the connection for the whole batch. The caller polls
    # `GET /api/agents/{name}/fan-out/{fan_out_id}`. Default False keeps the
    # blocking contract every existing caller depends on.
    async_mode: Optional[bool] = False
    # ent#1105: an edition may attribute this execution to a project. Checked
    # before the row exists; refused 422 project_attribution_unavailable in OSS.
    project_id: Optional[str] = Field(None, min_length=1, max_length=64)

    @field_validator("tasks")
    @classmethod
    def validate_tasks(cls, v: List[FanOutTask]) -> List[FanOutTask]:
        if len(v) == 0:
            raise ValueError("At least one task is required")
        if len(v) > MAX_TASKS:
            raise ValueError(f"Maximum {MAX_TASKS} tasks per fan-out")
        # Check for duplicate IDs
        ids = [t.id for t in v]
        if len(ids) != len(set(ids)):
            dupes = [i for i in ids if ids.count(i) > 1]
            raise ValueError(f"Duplicate task IDs: {set(dupes)}")
        return v

    @field_validator("max_concurrency")
    @classmethod
    def validate_concurrency(cls, v: int) -> int:
        if v < 1 or v > MAX_CONCURRENCY:
            raise ValueError(f"max_concurrency must be between 1 and {MAX_CONCURRENCY}")
        return v

    @field_validator("timeout_seconds")
    @classmethod
    def validate_timeout(cls, v: Optional[int]) -> Optional[int]:
        if v is None:
            return v
        if v < 10 or v > 3600:
            raise ValueError("timeout_seconds must be between 10 and 3600")
        return v

    @field_validator("policy")
    @classmethod
    def validate_policy(cls, v: str) -> str:
        if v != "best-effort":
            raise ValueError("Only 'best-effort' policy is supported")
        return v


class FanOutTaskResponse(BaseModel):
    """Result of a single fan-out subtask."""
    id: str
    status: str
    response: Optional[str] = None
    error: Optional[str] = None
    error_code: Optional[str] = None
    execution_id: Optional[str] = None
    cost: Optional[float] = None
    context_used: Optional[int] = None
    duration_ms: Optional[int] = None
    # trinity-enterprise#751: set when `status` is "pending_approval".
    request_id: Optional[str] = None


class FanOutResponse(BaseModel):
    """Aggregated fan-out result."""
    fan_out_id: str
    status: str
    total: int
    completed: int
    failed: int
    results: List[FanOutTaskResponse]
    # trinity-enterprise#751: subtasks held by the skill gate (neither run nor failed).
    pending_approval: int = 0
    # ent#1105: "failed" when a named project_id passed the check but the batch
    # (or, on a sync batch, one of its subtasks) was not attributed to it.
    project_attribution: Optional[str] = None


# --- #2670: the batch's read surface ----------------------------------------
#
# `FanOutResponse` is built in memory and returned exactly once. A caller whose
# HTTP call was killed by its own gateway timeout therefore has nothing to read,
# while N executions keep running. These two models are what the batch looks
# like when it is read back out of `schedule_executions` instead.
#
# Deliberately NOT a reuse of `FanOutResponse`: the aggregate has states the
# dispatch response cannot have (`running` — some rows are still going) and
# loses one it does have (`deadline_exceeded` is the DISPATCHER's verdict on its
# own outer deadline, not a property of any row). Two different questions, two
# shapes; making one serve both would mean a status vocabulary where half the
# values are unreachable depending on which way you arrived.

class FanOutBatchTask(BaseModel):
    """One subtask of a batch, as recorded on its execution row."""
    execution_id: str
    # The caller's own `FanOutTask.id`, persisted on the row as
    # `fan_out_task_id` since #2524. NULL on rows written before that column.
    task_id: Optional[str] = None
    status: str
    # The dispatched message — the only link back to the task the caller named
    # on rows that predate `task_id`.
    message: Optional[str] = None
    response: Optional[str] = None
    error: Optional[str] = None
    cost: Optional[float] = None
    context_used: Optional[int] = None
    duration_ms: Optional[int] = None
    model_used: Optional[str] = None
    started_at: Optional[str] = None
    completed_at: Optional[str] = None


class FanOutBatchStatus(BaseModel):
    """A fan-out batch read back from its execution rows (#2670)."""
    agent_name: str
    fan_out_id: str
    # `running` while any row is non-terminal; else `completed` when every row
    # succeeded, `partial` when some did, `failed` when none did. An empty batch
    # is unreachable here — the route 404s rather than reporting a batch of zero.
    status: str
    total: int
    completed: int
    failed: int
    running: int
    results: List[FanOutBatchTask]


# =============================================================================
# Git Models (routers/git.py)
# =============================================================================


class GitSyncRequest(BaseModel):
    """Request body for git sync operation."""
    message: Optional[str] = None  # Custom commit message
    paths: Optional[List[str]] = None  # Specific paths to sync
    strategy: Optional[str] = "normal"  # "normal", "pull_first", "force_push"

    @field_validator("paths")
    @classmethod
    def _reject_option_like_paths(cls, v: Optional[List[str]]) -> Optional[List[str]]:
        # The agent server passes `paths` to `git add`. An agent created on an
        # older base image runs `git add <paths>` without `--`, so an element
        # like `-f` is read as an option and force-stages an ignored file such
        # as `.env`, which the sync then pushes (ent#1117). Refuse it here, at
        # the edge every caller crosses. A dash elsewhere (`sub/-x.md`) is fine.
        # The element is echoed so the caller can find it (the 422 handler
        # drops `input`), but capped: the request body bounds nothing. Both
        # echoes go through repr(): a raw lone surrogate (legal as a JSON
        # escape) cannot be UTF-8 encoded, and pydantic-core then raises
        # while building the error, which is a 500 instead of this 422.
        for i, path in enumerate(v or []):
            if path.startswith("-"):
                shown = path if len(path) <= 200 else path[:200] + "\u2026"
                raise ValueError(
                    f"paths[{i}] {shown!r} starts with '-' and would be read by "
                    "git as an option; name a file that starts with '-' as "
                    f"{'./' + shown!r}"
                )
        return v


class GitPullRequest(BaseModel):
    """Request body for git pull operation."""
    strategy: Optional[str] = "clean"  # "clean", "stash_reapply", "force_reset"


class GitInitializeRequest(BaseModel):
    """Request body for git initialization."""
    repo_owner: str  # GitHub username or organization
    repo_name: str  # Repository name
    create_repo: bool = True  # Whether to create the repository if it doesn't exist
    private: bool = True  # Whether the new repository should be private
    description: Optional[str] = None  # Repository description


class GitHubPATRequest(BaseModel):
    """Request body for setting agent GitHub PAT."""
    pat: str


class AutoSyncToggle(BaseModel):
    enabled: bool


class FreezeSchedulesToggle(BaseModel):
    enabled: bool


class PullSyncToggle(BaseModel):
    """trinity-enterprise#703: the container's pull cycle on/off."""
    enabled: bool


# =============================================================================
# Image Generation Models (routers/image_generation.py)
# =============================================================================


class ImageGenerateRequest(BaseModel):
    prompt: str
    use_case: Optional[str] = "general"
    aspect_ratio: Optional[str] = "1:1"
    refine_prompt: Optional[bool] = True


# =============================================================================
# Internal Models (routers/internal.py)
# =============================================================================


class InternalTaskExecutionRequest(BaseModel):
    """Request model for internal task execution via TaskExecutionService."""
    agent_name: str
    message: str
    triggered_by: str = "schedule"
    model: Optional[str] = None
    timeout_seconds: Optional[int] = None  # TIMEOUT-001: None = use agent's config (default 15 min)
    allowed_tools: Optional[List[str]] = None
    execution_id: Optional[str] = None
    async_mode: bool = False
    # #171: optional schedule metadata surfaced in the agent's execution context block.
    schedule_name: Optional[str] = None
    schedule_cron: Optional[str] = None
    schedule_next_run: Optional[str] = None
    attempt: Optional[int] = None
    # ent#498: deliver this run's output into the named person's Main Workspace
    # chat with the agent. The scheduler carries only the ADDRESS — it cannot
    # import the portal package to resolve a session, and it always sends
    # `execution_id`, so channel columns passed as kwargs would be inert
    # (#2426). `execute_task_internal` resolves and stamps the pre-created row
    # before dispatch.
    deliver_to_workspace_email: Optional[str] = None


class ScheduleEmailMeRequest(BaseModel):
    """ent#1391: mail each run of this schedule to me (the caller), or stop. No address: it is the caller's own."""
    enabled: bool = True


class InternalScheduleRetryDroppedRequest(BaseModel):
    """ent#1391: the scheduler dropped a pending retry of this failed attempt."""
    execution_id: str


class InternalPreCheckRequest(BaseModel):
    """The schedule a pre-check is gating (#3966). Every field is optional: a
    bodyless request (an older scheduler) runs the hook exactly as before."""
    schedule_id: Optional[str] = None
    schedule_name: Optional[str] = None
    schedule_message: Optional[str] = None


class ValidateExecutionRequest(BaseModel):
    """Request model for triggering execution validation."""
    execution_id: str
    agent_name: str
    schedule_id: str
    original_message: str
    execution_response: str
    custom_prompt: Optional[str] = None
    timeout_seconds: int = 120


class InternalAuditRequest(BaseModel):
    """Request model for audit log entries from MCP server."""
    event_type: str          # AuditEventType value
    event_action: str        # e.g. "tool_call"
    source: str = "mcp"      # Always "mcp" for MCP server calls
    # MCP auth context
    mcp_key_id: Optional[str] = None
    mcp_key_name: Optional[str] = None
    mcp_scope: Optional[str] = None
    actor_agent_name: Optional[str] = None
    # #848: a keyless inline-auth caller has no key and no agent — the verified
    # email is its only identity. Without this field Pydantic would silently
    # DROP it (extra='ignore' by default), leaving an unattributable audit row
    # and no error to notice.
    actor_email: Optional[str] = None
    # Target
    target_type: Optional[str] = None
    target_id: Optional[str] = None
    # Request correlation (#905): lets an MCP `mcp_operation` row be joined to
    # the backend `git_operation`/etc. row it triggered, when the MCP tool
    # forwards the same X-Request-ID it sends on the proxied backend call.
    request_id: Optional[str] = None
    # Details
    details: Optional[Dict] = None


# =============================================================================
# Logs Models (routers/logs.py)
# =============================================================================


class RetentionConfig(BaseModel):
    """Retention configuration."""
    retention_days: int = Field(..., ge=1, le=3650, description="Days to retain logs")
    archive_enabled: bool = Field(..., description="Whether archival is enabled")
    cleanup_hour: int = Field(..., ge=0, le=23, description="Hour (UTC) to run nightly archival")


class ArchiveRequest(BaseModel):
    """Manual archive request."""
    retention_days: Optional[int] = Field(None, ge=1, le=3650, description="Override retention days")
    delete_after_archive: bool = Field(True, description="Delete originals after archiving")


# =============================================================================
# Loops Models (routers/loops.py)
# =============================================================================


MAX_RUNS_LIMIT = 100


MAX_MESSAGE_LEN = 100_000


MAX_DELAY_SECONDS = 3600


MAX_TIMEOUT_PER_RUN = 7200


MAX_STOP_SIGNAL_LEN = 200


MAX_DURATION_SECONDS = 604_800  # 7 days — hard ceiling on the wall-clock deadline


MAX_CONSECUTIVE_FAILURES_LIMIT = 100  # #1167 — cap on the continue-mode circuit breaker


class StartLoopRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=MAX_MESSAGE_LEN)
    max_runs: int = Field(..., ge=1, le=MAX_RUNS_LIMIT)
    stop_signal: Optional[str] = Field(default=None, max_length=MAX_STOP_SIGNAL_LEN)
    delay_seconds: int = Field(default=0, ge=0, le=MAX_DELAY_SECONDS)
    timeout_per_run: Optional[int] = Field(default=None, ge=10, le=MAX_TIMEOUT_PER_RUN)
    # #1156: optional loop-level wall-clock deadline. NULL = unbounded
    # (max_runs is still the hard stop). Lower bound vs the per-run timeout
    # is validated in the endpoint (needs the agent's configured timeout).
    max_duration_seconds: Optional[int] = Field(default=None, ge=1, le=MAX_DURATION_SECONDS)
    # #1155: optional per-loop USD cost budget. NULL = no limit (max_runs is
    # still the hard stop). Enforced as an iteration-boundary gate — the loop
    # stops before the next run once accumulated cost meets/exceeds the budget
    # (stop_reason='budget_exhausted'). The current run always finishes, so one
    # run (including the first) can overshoot. No upper cap — allow sub-cent.
    max_cost_usd: Optional[float] = Field(default=None, gt=0)
    # #1157: doom-loop detection. Stop the loop after K consecutive runs whose
    # response fingerprint (SHA-256 of normalized text) is identical. 0 disables;
    # default 3. 1 is nonsensical ("repeated identical" needs ≥2) → rejected.
    no_progress_threshold: Optional[int] = Field(default=3, ge=0)
    # #1167: failure policy. 'abort' (default) = fail-fast, backward compatible;
    # 'continue' tolerates failed iterations up to max_consecutive_failures.
    on_failure: Literal["abort", "continue"] = "abort"
    max_consecutive_failures: int = Field(
        default=3, ge=1, le=MAX_CONSECUTIVE_FAILURES_LIMIT
    )
    model: Optional[str] = None
    allowed_tools: Optional[List[str]] = None

    @field_validator("stop_signal")
    @classmethod
    def _normalize_stop_signal(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        return v or None  # empty after strip → fixed mode

    @field_validator("no_progress_threshold")
    @classmethod
    def _validate_no_progress_threshold(cls, v: Optional[int]) -> Optional[int]:
        if v == 1:
            raise ValueError(
                "no_progress_threshold must be 0 (disabled) or >= 2; "
                "1 would stop after the first success"
            )
        return v


class StartLoopResponse(BaseModel):
    loop_id: str
    status: str
    agent_name: str
    max_runs: int
    on_failure: str = "abort"  # #1167


class LoopRunResponse(BaseModel):
    run_number: int
    execution_id: Optional[str] = None
    status: str
    response_preview: Optional[str] = None
    cost: Optional[float] = None
    duration_ms: Optional[int] = None
    error: Optional[str] = None
    started_at: str
    completed_at: Optional[str] = None


class LoopStatusResponse(BaseModel):
    loop_id: str
    agent_name: str
    status: str
    max_runs: int
    runs_completed: int
    failed_runs: int = 0  # #1167
    on_failure: str = "abort"  # #1167
    max_consecutive_failures: int = 3  # #1167
    stop_reason: Optional[str] = None
    last_response: Optional[str] = None
    error: Optional[str] = None
    runs: List[LoopRunResponse]
    created_at: str
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    # #1156: wall-clock deadline (NULL = unbounded) + elapsed since started_at
    # (frozen at completed_at once terminal). Both NULL before the loop runs.
    max_duration_seconds: Optional[int] = None
    elapsed_seconds: Optional[int] = None
    # #1155: cost budget (NULL = unbounded) + total_cost computed on read as
    # the sum of agent_loop_runs.cost (NULL→0). total_cost is always a float,
    # 0.0 for a zero-run loop.
    max_cost_usd: Optional[float] = None
    total_cost: float = 0.0
    # #1157: no-progress threshold (NULL = disabled / legacy loop).
    no_progress_threshold: Optional[int] = None


class StopLoopResponse(BaseModel):
    loop_id: str
    status: str  # "stopping" | "already_done"


# =============================================================================
# Agent Self-Reminders (#1296) — routers/reminders.py
# =============================================================================

# Env-tunable abuse bounds. Read once at import; the router enforces the stateful
# ones (pending cap, daily cap, resolved-window) with real DB counts, while the
# field caps below are the hard Pydantic ceilings (422 before any DB work).
REMINDER_MESSAGE_MAX_CHARS = int(os.getenv("REMINDER_MESSAGE_MAX_CHARS", "4000"))
# Min delay ≥ the 60s scheduler reload interval so a reminder can be armed before
# it is due (a near-min reminder fires ~one interval late, never dropped).
REMINDER_MIN_DELAY_SECONDS = int(os.getenv("REMINDER_MIN_DELAY_SECONDS", "60"))
# Max delay 30 days — deliberately < the 180-day soft-delete name reservation, so
# a pending reminder can never outlive the reuse of its agent's name.
REMINDER_MAX_DELAY_SECONDS = int(os.getenv("REMINDER_MAX_DELAY_SECONDS", "2592000"))
# Concurrency cap on pending reminders per agent (429 on a real pending count).
MAX_PENDING_REMINDERS_PER_AGENT = int(os.getenv("MAX_PENDING_REMINDERS_PER_AGENT", "25"))
# Durable rolling-24h create cap — the non-fail-open backstop against
# self-perpetuation (a reminder can itself call set_reminder). 429.
MAX_REMINDERS_PER_AGENT_PER_DAY = int(os.getenv("MAX_REMINDERS_PER_AGENT_PER_DAY", "100"))


class ReminderCreate(BaseModel):
    """Request body for an agent scheduling a one-shot self-reminder (#1296).

    Exactly one of ``fire_at`` (absolute ISO-8601) or ``delay_seconds``
    (relative) must be supplied — the XOR is validated below. The resolved
    fire instant's min/max window and the timeout clamp are enforced at the
    router against the agent's config (they need the live agent cap).
    """
    message: str = Field(..., min_length=1, max_length=REMINDER_MESSAGE_MAX_CHARS)
    fire_at: Optional[str] = Field(
        default=None,
        description="Absolute ISO-8601 time to fire (UTC recommended). XOR delay_seconds.",
    )
    delay_seconds: Optional[int] = Field(
        default=None,
        gt=0,
        description="Relative delay in seconds from now. XOR fire_at.",
    )
    model: Optional[str] = None
    timeout_seconds: Optional[int] = Field(default=None, ge=10)
    allowed_tools: Optional[List[str]] = None

    @field_validator("fire_at")
    @classmethod
    def _check_fire_at_iso(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        # Delegate to the SAME parser reminder_service._resolve_fire_at uses, so
        # "the validator accepted it" implies "the parser can parse it" BY
        # CONSTRUCTION (#1831). A local re-implementation diverged: this used
        # v.replace("Z", "+00:00") (EVERY Z) against the parser's trailing-Z-only
        # strip, so a mid-string Z passed here and then raised ValueError out of
        # the unguarded service call — HTTP 500. Do not reintroduce a local
        # normalization to match _validate_iso8601 above: that value is never
        # re-parsed, so it has no parser to agree with. This one does.
        try:
            parse_iso_timestamp(v)
        except (ValueError, AttributeError):
            raise ValueError("fire_at must be an ISO-8601 timestamp")
        # Return v UNCHANGED — never canonicalized. The create-idempotency key
        # hashes raw_fire_spec() == f"fire_at={self.fire_at}" (Invariant #18), so
        # rewriting it here forks the key and double-creates on a client retry.
        return v

    @model_validator(mode="after")
    def _check_fire_spec_xor(self) -> "ReminderCreate":
        has_fire_at = self.fire_at is not None
        has_delay = self.delay_seconds is not None
        if has_fire_at == has_delay:
            raise ValueError(
                "Provide exactly one of fire_at (absolute) or delay_seconds (relative)."
            )
        return self

    def raw_fire_spec(self) -> str:
        """The literal fire spec as supplied — the create-idempotency key hashes
        this (NOT the resolved instant), so a ``delay_seconds`` client-retry
        dedupes instead of resolving ``now+delay`` to a fresh key each call."""
        if self.delay_seconds is not None:
            return f"delay_seconds={self.delay_seconds}"
        return f"fire_at={self.fire_at}"


class ReminderSummary(BaseModel):
    """List-response model for a reminder (#1296)."""
    id: str
    agent_name: str
    message: str
    fire_at: str
    status: str  # pending | firing | fired | cancelled | failed
    created_at: str
    fired_at: Optional[str] = None
    cancelled_at: Optional[str] = None
    # #1806: derived at read time (NOT a column) — true when this reminder is
    # still live but its agent has autonomy off, so the scheduler will not arm
    # it. Without this a held reminder is indistinguishable from a healthy one:
    # `pending` with a fire_at that quietly slides into the past.
    autonomy_hold: bool = False

    class Config:
        from_attributes = True


class Reminder(ReminderSummary):
    """Detail-response model — full reminder row (#1296)."""
    model: Optional[str] = None
    timeout_seconds: Optional[int] = None
    allowed_tools: Optional[List[str]] = None
    execution_id: Optional[str] = None
    fire_attempts: int = 0
    error: Optional[str] = None


# =============================================================================
# Messages Models (routers/messages.py)
# =============================================================================


class IntentKeyFields(BaseModel):
    """Caller-declared cross-execution idempotency (ent#665) for the human-facing
    sends: send_message, call_user and the group messages. Absent → unchanged."""
    idempotency_key: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=200,
        pattern=r"^[A-Za-z0-9_.:/-]+$",
        description=(
            "A stable name for what you are telling them (e.g. 'gcp-ceiling-correction'). "
            "Across ALL your runs, a send with the same key to the same recipient within "
            "idempotency_ttl is delivered once; later ones return sent=false. Never derived "
            "from the text: change the key when the information changes."
        ),
    )
    idempotency_ttl: Optional[StrictInt] = Field(
        default=None,
        ge=60,
        le=86400,
        description="Suppression window in seconds (60–86400, default 86400). Needs idempotency_key.",
    )

    @model_validator(mode="after")
    def _ttl_needs_key(self):
        if self.idempotency_ttl is not None and not self.idempotency_key:
            raise ValueError("idempotency_ttl needs idempotency_key")
        return self


class VoiceReplyRequest(IntentKeyFields):
    """Body for POST /api/agents/{name}/voice-reply (send_voice_reply MCP tool, ent#117).

    ``text`` is spoken as a voice note on the channel the ``execution_id`` came from.
    ``dedup_label`` lets an agent intentionally send two voice notes in one turn.

    An address — ``to`` (a role, ent#606) or, deprecated, ``recipient_email``,
    never both — plus ``channel`` sends the note to a person instead: the
    proactive path a scheduled run uses (abilityai/trinity-enterprise#700).
    ``channel`` comes with an address or not at all. ``execution_id`` stays
    required: it is the caller check and the #1084 dedup scope on both paths.
    ``idempotency_key`` / ``idempotency_ttl`` (ent#665) come with an address too:
    the #1084 scope is one execution, and a scheduler retry is a new one.
    """
    text: str = Field(min_length=1, max_length=4096)
    execution_id: str = Field(min_length=1)
    dedup_label: str = ""
    recipient_email: Optional[EmailStr] = None
    to: Optional[Literal["primary", "approver", "viewer"]] = None
    channel: Optional[Literal["telegram", "slack", "whatsapp"]] = None

    @model_validator(mode="after")
    def _address_is_whole(self):
        if self.to and self.recipient_email:
            raise ValueError("address a voice note with `to` (a role) or recipient_email, not both")
        if bool(self.to or self.recipient_email) != bool(self.channel):
            raise ValueError("an addressed voice note needs a channel, and a channel needs an address")
        if self.idempotency_key and not (self.to or self.recipient_email):
            raise ValueError("idempotency_key applies to an addressed voice note")
        return self


class SendMessageRequest(IntentKeyFields):
    """Request to send a proactive message to a user.

    Address it with ``to`` — a ROLE the platform resolves through the agent's
    assignments (ent#606) — or, deprecated, with ``recipient_email``. Exactly
    one of the two.
    """
    recipient_email: Optional[EmailStr] = Field(
        default=None,
        description=(
            "Deprecated — name a role with `to` instead. Verified email of the recipient. "
            "Must be in agent_sharing with allow_proactive=1."
        ),
    )
    to: Optional[str] = Field(
        default=None,
        max_length=128,
        description=(
            "The role to message (ent#606): primary | approver | viewer, or a canon role "
            "`role:<id>`. The platform resolves who receives it: the person in the role, or, "
            "for `role:<id>` with no person, the agent that holds the seat. `operator` is not "
            "a message recipient — raise an ask of type alert instead."
        ),
    )
    text: str = Field(
        ...,
        min_length=1,
        max_length=4096,
        description="Message content (max 4096 characters)"
    )
    channel: Literal["auto", "telegram", "slack", "web"] = Field(
        default="auto",
        description="Target channel. 'auto' tries channels in order: telegram -> slack -> web"
    )
    reply_to_thread: bool = Field(
        default=False,
        description="Continue in last thread if one exists (channel-dependent)"
    )
    execution_id: Optional[str] = Field(
        default=None,
        max_length=200,
        description=(
            "The execution this send belongs to (effect-scoped idempotency, #1084). "
            "A re-delivery of the same turn dedupes to one send per (recipient, channel). "
            "Fail-open when absent."
        ),
    )
    dedup_label: str = Field(
        default="",
        max_length=200,
        description=(
            "Optional discriminator (#1084) to intentionally send two distinct "
            "messages to the same recipient in one turn. Default → at-most-one."
        ),
    )

    @field_validator("to")
    @classmethod
    def _check_to(cls, v: Optional[str]) -> Optional[str]:
        return _role_address(v, ("primary", "approver", "viewer"))

    @model_validator(mode="after")
    def _one_address(self):
        if bool(self.to) == bool(self.recipient_email):
            raise ValueError("address the message with exactly one of `to` (a role) or recipient_email")
        return self


class SendMessageResponse(BaseModel):
    """Response from sending a proactive message.

    The ent#665 fields are set only when the request carried an idempotency_key;
    the route uses ``response_model_exclude_unset`` so a keyless response is
    unchanged. ``sent=false`` + ``suppressed_by`` means nothing was delivered
    because an earlier run already sent it. ``delivery`` is set only for a
    Workspace delivery (trinity-enterprise#1221).
    """
    success: bool
    channel: str
    message_id: Optional[str] = None
    error: Optional[str] = None
    sent: Optional[bool] = None
    suppressed_by: Optional[str] = None
    first_sent_at: Optional[str] = None
    first_execution_id: Optional[str] = None
    # trinity-enterprise#1221: set only for a Workspace delivery —
    # "workspace_inbox" = in their conversation, nothing notifies them.
    # trinity-enterprise#1853: or, for the agent that holds a role's seat,
    # started | queued | waiting_for_approval | not_delivered (+ the reason).
    delivery: Optional[str] = None
    delivery_reason: Optional[str] = None


class ProactiveShareUpdate(BaseModel):
    """Request to update allow_proactive flag for a share."""
    email: EmailStr
    allow_proactive: bool


class ProactiveSharesResponse(BaseModel):
    """List of emails with proactive messaging enabled."""
    agent_name: str
    emails: list[str]


# =============================================================================
# Notifications Models (routers/notifications.py)
# =============================================================================


class DismissAllRequest(BaseModel):
    """Body for bulk-dismissing notifications (#1017)."""
    agent_name: Optional[str] = None


# =============================================================================
# Operator Queue Models (routers/operator_queue.py)
# =============================================================================


class OperatorResponse(BaseModel):
    """Body for responding to a queue item."""
    response: str
    # #3242: carries the instruction with the reserved "(something else)"
    # decision; bounded like the Workspace answer and the resume frame.
    response_text: Optional[str] = Field(default=None, max_length=4000)
    # #2915: a response to an item the agent changed or closed on its side is
    # refused with 409 `item_diverged` unless the human has SEEN the divergence
    # and answers anyway. The UI sets this on the second click, after showing it.
    acknowledge_divergence: bool = False


def _blank_reason_is_none(value: Optional[str]) -> Optional[str]:
    """An empty or whitespace-only cancel reason is no reason."""
    if isinstance(value, str):
        return value.strip() or None
    return value


class OperatorCancel(BaseModel):
    """Optional body for cancelling one queue item (trinity-enterprise#611).

    `reason` is the operator's note to the agent: recorded on the row and framed
    as data in the agent's wake turn. Never written into an audit row (the row
    records only whether one was given) and never shown to a Workspace client.
    """
    reason: Optional[str] = Field(None, max_length=500)

    _blank_is_none = field_validator("reason")(_blank_reason_is_none)


class OperatorReaddress(BaseModel):
    """Body for an admin re-addressing one pending card
    (abilityai/trinity-enterprise#1096).

    `to`: `rule` re-runs the rule that raised the card (a registered platform
    family's resolver, or the role a role-addressed row went to); `admin`
    moves a registered family's card to the admin seat. There is no person
    picker. `reason` is required (1-500 chars after trimming); only whether one
    was given reaches the audit row."""
    to: Literal["rule", "admin"]
    reason: str = Field(..., max_length=500)

    @field_validator("reason")
    @classmethod
    def _reason_present(cls, value: str) -> str:
        value = (value or "").strip()
        if not value:
            raise ValueError("reason must be 1 to 500 characters after trimming")
        return value


class OperatorAskCreate(BaseModel):
    """Body for an agent raising an ask through the platform
    (trinity-enterprise#611): `POST /api/agents/{name}/operator-queue`.

    TYPES ONLY. Every limit and rule — sizes, the deadline floor, the roles,
    the re-ask link — is checked by the ask sink (`services/ask_service.py`),
    so each refusal carries a NAMED code the agent can act on, instead of a
    generic validation error. Unknown fields are refused: the platform decides
    the channel, who raised the ask and whom it resolved to, never the body.
    """
    model_config = ConfigDict(extra="forbid")

    request_id: str
    title: str
    question: Optional[str] = None
    type: Optional[str] = None
    priority: Optional[str] = None
    options: Optional[List[Any]] = None
    context: Optional[Dict[str, Any]] = None
    proposal: Optional[Dict[str, Any]] = None
    expires_at: Optional[str] = None
    to: Optional[str] = None
    supersedes_expired: Optional[str] = None
    replaces: Optional[str] = None  # #3247 — one of the agent's own PENDING asks this one replaces


class OperatorAskWithdraw(BaseModel):
    """Body for an agent withdrawing one of its own pending asks
    (trinity-enterprise#901): `POST /api/agents/{name}/operator-queue/{request_id}/withdraw`.

    TYPES ONLY, like `OperatorAskCreate`: the reason's bound (1..500 after
    trimming) is the ask sink's, so the refusal is a NAMED `invalid_reason`.
    Unknown fields are refused — the ending is the platform's to record.
    """
    model_config = ConfigDict(extra="forbid")

    reason: Any = None


class SkillGateCheckRequest(BaseModel):
    """What the in-container skill-gate hook asks (trinity-enterprise#752):
    `POST /api/skill-gate/check`, with the agent's own key.

    No field names an agent — the platform takes it from the key. `names` is
    every name the invoked skill (or a subagent's preloads) answers to;
    `resolved` is False when the hook could not tell which skill a call loads.
    The bounds are the hook's own: a body outside them is a 422, which the
    hook reads as "no answer".
    """
    model_config = ConfigDict(extra="forbid")

    via: Literal["skill_tool", "subagent_preload"]
    invoked: Optional[str] = Field(default=None, max_length=256)
    names: List[Annotated[str, Field(max_length=256)]] = Field(default_factory=list, max_length=64)
    resolved: bool = True
    subagent: Optional[str] = Field(default=None, max_length=256)
    execution_id: Optional[str] = Field(default=None, max_length=128)
    marker: Optional[bool] = None


class SkillGateCheckResponse(BaseModel):
    """The verdict. `allowed` is the only field the hook acts on; `message`
    is what the model reads when it is refused."""
    allowed: bool
    gated: bool
    message: Optional[str] = None


class PeerSkillEnforcementResponse(BaseModel):
    """`GET /api/agents/{agent_name}/peer-skills/enforcement`
    (abilityai/trinity-enterprise#925): does the agent enforce peer skill
    grants inside itself? `reachable` — a peer could reach one of its library
    skills without a grant; `hook` — the ent#754 hook state, read only when
    reachable. Both null for anyone but a person who may manage the agent's
    skills."""
    reachable: Optional[bool] = None
    hook: Optional[str] = None


class SkillGateSetRequest(BaseModel):
    """`PUT /api/agents/{agent_name}/skill-gates/{skill_name}` (trinity-enterprise#753).

    Only the fields sent are applied: on an existing gate an omitted field keeps
    its stored value, and `deadline_hours: null` resets to the 24-hour default.
    Typed loosely on purpose and checked by the service, so a bad value gets a
    NAMED refusal (`invalid_approver`, `approver_unavailable`, `unknown_role`,
    `invalid_deadline`) — and a JSON `true` or `"24"` is refused rather than
    coerced to an int.
    """
    model_config = ConfigDict(extra="forbid")

    approver: Optional[Any] = Field(
        default=None,
        description="Who approves: 'primary' (default), 'approver' (where offered), or a canon role "
                    "this agent's roster names, as 'role:<id>' (stored lower-cased; trinity-enterprise#848).")
    deadline_hours: Optional[Any] = Field(
        default=None, description="Hours an approver has, 1 to 168; null for the 24-hour default.")


class SkillGateEntry(BaseModel):
    """One gated skill on one agent (trinity-enterprise#753)."""
    skill_name: str
    approver: str
    deadline_hours: Optional[int] = None
    origin: str                         # set | library_default
    set_by: Optional[str] = None
    set_by_agent: Optional[str] = None
    set_at: Optional[str] = None
    approver_reachable: Optional[bool] = None
    # trinity-enterprise#881: why nobody can approve — `unfilled` | `not_shared` — or null.
    approver_unreachable: Optional[str] = None


class SkillGateApproverStatus(BaseModel):
    """One approver kind as the caller sees it (trinity-enterprise#754): does it
    reach anyone now, and is the caller one of its people. Booleans only — the
    map is readable by every viewer and by agent keys, so it names no person.

    trinity-enterprise#848: a canon role on this agent's roster follows the
    kinds — `kind` is the value a gate stores (`role:<id>`), `role_id` the id,
    `label` what to show (the role's title, else the humanised id). Both are
    null for a kind."""
    kind: str
    reachable: bool
    viewer_fills: bool
    label: Optional[str] = None
    role_id: Optional[str] = None
    # trinity-enterprise#881: why it reaches nobody — `unfilled` (nobody fills
    # it) | `not_shared` (its people can't open the agent) — or null.
    unreachable: Optional[str] = None
    # trinity-enterprise#1630: who approves while nobody holds the primary seat
    # (`owner` | `approver`), or null.
    stood_in: Optional[str] = None


class SkillGateMapResponse(BaseModel):
    """`GET /api/agents/{agent_name}/skill-gates`. `approver_kinds` is what this
    install can resolve — `primary` only on OSS; canon roles are not kinds and
    appear only in `approvers` (trinity-enterprise#848). `cleared_defaults` are library
    defaults the owner cleared; they gate nothing while the skill stays assigned.

    trinity-enterprise#754: `approvers` is `approver_kinds` with each kind's
    reach and whether the caller fills it. `hook` is the in-agent gate check's
    state (`ok`, `missing`, `not_root_owned`, `writable`, `unsupported_runtime`,
    `skipped` — Claude Code is not applying the managed hooks,
    trinity-enterprise#1176 — `predates` or `unknown`), read only on `?probe=true` by a person who may
    manage the agent's skills; null otherwise."""
    agent_name: str
    gates: List[SkillGateEntry]
    cleared_defaults: List[str] = Field(default_factory=list)
    approver_kinds: List[str]
    default_deadline_hours: int
    approvers: List[SkillGateApproverStatus] = Field(default_factory=list)
    hook: Optional[str] = None


class SkillGateWriteResponse(BaseModel):
    """What `PUT .../skill-gates/{skill_name}` did. `warnings`:
    `approver_unassigned` (the approver kind reaches nobody now, so a gated
    request would be refused), `approver_not_shared` (its people can't open
    the agent, so they would never see the approval — trinity-enterprise#881)
    and `marker_not_written` (the running agent's
    fail-closed marker could not be written; the check re-syncs it)."""
    agent_name: str
    skill_name: str
    gate: SkillGateEntry
    changed: bool
    warnings: List[str] = Field(default_factory=list)


class SkillGateClearResponse(BaseModel):
    """What `DELETE .../skill-gates/{skill_name}` did. `cleared`: `deleted`,
    `tombstoned` (a library-assigned skill — its default stays off), or null."""
    agent_name: str
    skill_name: str
    changed: bool
    cleared: Optional[str] = None


class BulkCancelRequest(BaseModel):
    """Body for bulk-cancelling pending queue items (#1017).

    The client sends the ids it actually rendered, so a sync-loop race can
    never cancel items the operator never saw. `reason` (trinity-enterprise#611)
    is one note for the whole sweep, recorded on every row it ends.
    """
    ids: List[str] = Field(..., min_length=1, max_length=500)
    reason: Optional[str] = Field(None, max_length=500)

    _blank_is_none = field_validator("reason")(_blank_reason_is_none)


class ClearResolvedRequest(BaseModel):
    """Body for clearing the Resolved tab (#1017)."""
    agent_name: Optional[str] = None


# =============================================================================
# Paid Models (routers/paid.py)
# =============================================================================


class PaidChatRequest(BaseModel):
    message: str
    session_id: Optional[str] = None


# =============================================================================
# Public Models (routers/public.py)
# =============================================================================


class PublicChatHistoryResponse(BaseModel):
    """Response model for chat history endpoint."""
    messages: List[dict]
    session_id: str
    message_count: int


class ClearSessionResponse(BaseModel):
    """Response model for clear session endpoint."""
    cleared: bool
    new_session_id: Optional[str] = None


# =============================================================================
# Public Memory Models (routers/public_memory.py)
# =============================================================================


class WriteUserMemoryRequest(BaseModel):
    execution_id: str = Field(..., min_length=1, max_length=200)
    memory_text: str = Field(..., max_length=8000)


class RecordDecisionRequest(BaseModel):
    """Body for POST /api/agents/{name}/decisions — a companion records a
    decision for the seat it is serving (trinity-enterprise#638, R25). The
    seat is resolved server-side from `execution_id`, never sent. The grammar
    (one line per field, alternatives required, `review_by` a date) is checked
    by `services/seat_decision_service.validate_record`, which answers with a
    named receipt — these caps only bound the body."""
    execution_id: str = Field(..., min_length=1, max_length=200)
    outcome: str = Field(..., max_length=16)            # approved | deferred | killed
    decided: str = Field(..., max_length=2000)
    alternatives: List[str] = Field(default_factory=list, max_length=32)
    criterion: str = Field(..., max_length=2000)
    reversal: str = Field(..., max_length=2000)
    review_by: str = Field(..., max_length=32)
    scope: str = Field("seat", max_length=16)           # seat | direction
    notes: Optional[str] = Field(None, max_length=4000)
    ask_class: Optional[str] = Field(None, max_length=128)
    decided_by_role: Optional[str] = Field(None, max_length=128)
    cites: List[str] = Field(default_factory=list, max_length=32)
    request_id: Optional[str] = Field(None, max_length=200)


# =============================================================================
# Schedules Models (routers/schedules.py)
# =============================================================================


class ScheduleUpdateRequest(BaseModel):
    """Request model for updating a schedule."""
    name: Optional[str] = None
    cron_expression: Optional[str] = None
    message: Optional[str] = None
    enabled: Optional[bool] = None
    timezone: Optional[str] = None
    description: Optional[str] = None
    timeout_seconds: Optional[int] = None
    allowed_tools: Optional[List[str]] = None
    model: Optional[str] = None  # Model override (MODEL-001)
    # Retry configuration (RETRY-001)
    max_retries: Optional[int] = None
    retry_delay_seconds: Optional[int] = None
    # Validation configuration (VALIDATE-001)
    validation_enabled: Optional[bool] = None
    validation_prompt: Optional[str] = None
    validation_timeout_seconds: Optional[int] = None
    # ent#498. The handler uses `exclude_unset=True`, so omitting the field
    # leaves it alone while an explicit `null` CLEARS the delivery target — the
    # only way to turn delivery off, and the reason this is not `= Field(...)`.
    deliver_to_workspace_email: Optional[str] = None

    @field_validator("deliver_to_workspace_email")
    @classmethod
    def _normalize_delivery_email(cls, v: Optional[str]) -> Optional[str]:
        """Same normalisation as `ScheduleCreate` — see `db_models.py` for why.

        Deliberately re-stated rather than imported: `models.py` is the API
        contract layer and `db_models.py` the persistence layer, and the one
        import between them today runs the other way. Pinned equal by
        `tests/unit/test_ent498_workspace_delivery.py`, which drives BOTH models
        over one table of inputs, so a divergence fails rather than shipping an
        update path laxer than the create path.
        """
        from db_models import ScheduleCreate

        return ScheduleCreate._normalize_delivery_email(v)


class ScheduleRunsAsReason(BaseModel):
    """Why a schedule's runs have the tier `runs_as` names (#4281)."""
    # creator_owner_tier | no_recorded_creator | creator_seated | creator_not_owner_tier |
    # seat_reach_off | agent_has_no_owner | creator_lost_access | creator_missing |
    # unknown (the cause could not be read). creator_lost_access and creator_missing
    # do not run at all (trinity-enterprise#1623).
    code: str
    message: str


class ScheduleResponse(BaseModel):
    """Response model for schedule data."""
    id: str
    agent_name: str
    name: str
    cron_expression: str
    message: str
    enabled: bool
    timezone: str
    description: Optional[str]
    created_at: datetime
    updated_at: datetime
    last_run_at: Optional[datetime]
    next_run_at: Optional[datetime]
    # #913: null means "inherit from agent_ownership.execution_timeout_seconds".
    timeout_seconds: Optional[int] = None
    allowed_tools: Optional[List[str]] = None
    model: Optional[str] = None  # Model override (MODEL-001)
    # Validation configuration (VALIDATE-001)
    validation_enabled: bool = False
    validation_prompt: Optional[str] = None
    validation_timeout_seconds: int = 120
    # ent#498: surfaced so an API/MCP caller can read back what it set. Without
    # it the field is silently dropped from every response — `ScheduleResponse`
    # is built with `**schedule.model_dump()`, and pydantic ignores extra keys.
    deliver_to_workspace_email: Optional[str] = None
    # ent#1391: whether each run's result is mailed, and whether to THIS caller.
    # Never the address: a person the agent is shared with must not read the
    # owner's email off a schedule read, and the caller's own needs no echo.
    # Set only through POST .../schedules/{id}/email-me, by the person it mails.
    email_results: bool = False
    email_results_to_me: bool = False
    # Why the last result mail did not go (NULL after one that went), for the
    # schedule card: a dropped mail is never silent.
    email_results_error: Optional[str] = None
    email_results_error_at: Optional[str] = None
    # abilityai/trinity-enterprise#1401: whether THIS caller may try to turn
    # result mail on for themselves here: a person at the owner tier, with an
    # address, on an instance that can deliver (`schedule_result_email.can_start`,
    # the rule the email-me route refuses by). An affordance, never authorization,
    # and not a promise: the send can still be refused, and the route checks
    # everything again. Never an address. Defaults False, like the other
    # `can_*` fields: a response built without it offers nothing.
    can_email_results: bool = False
    # ent#875: whether THIS caller may mint, rotate, revoke or read the schedule's
    # webhook (its creator, the agent owner, an admin). Computed server-side by
    # both checks the webhook routes enforce — the principal rule (a person, or an
    # agent key holding `schedules.manage`, trinity-enterprise#719) and the share
    # tier — the client has no numeric user id to compare an owner id against,
    # and the creator's id is not exposed.
    # Defaults False: a response built without the predicate claims nothing.
    can_manage_webhook: bool = False
    # #4281: the tier this schedule's runs get, computed live from its creator
    # (`turn_tier_service.schedule_run_tier`). `shared_person` runs have no
    # shell and no owner-added tools. None = not computed (a lookup failed),
    # never a guessed `owner`.
    runs_as: Optional[Literal["owner", "seat", "shared_person"]] = None
    runs_as_reason: Optional[ScheduleRunsAsReason] = None
    # Whether the caller created it. The creator's id stays unexposed.
    created_by_you: bool = False
    # The creator's display name, else username: only for the agent's owner
    # tier and for an agent key that is not acting for a shared person.
    created_by: Optional[str] = None
    # trinity-enterprise#1623: whether the person who created it can still open
    # the agent. Only beside `created_by` (the owner tier), for a schedule the
    # caller did not create; None when it cannot be told or is not shown. A
    # schedule whose creator cannot does not run.
    created_by_has_access: Optional[bool] = None
    # Whether THIS caller may take the schedule over (#4281): a person at the
    # agent's owner tier who did not create it, on a schedule whose runs are a
    # shared person's because of its creator. Defaults False, like
    # `can_manage_webhook`.
    can_take_over: bool = False
    # Whether THIS caller's Run now would have more access than the schedule's
    # own runs (a person at the owner tier, on a schedule another person's
    # access rates): the page then shows a review first, and the run carries
    # the caller's access only with the reviewed `updated_at`
    # (`ScheduleTriggerRequest`). True when it could not be computed.
    run_now_lifts: bool = False
    # #4902: whether this schedule will fire, and when it will not, why. Never
    # true for a schedule held by a fixed, readable reason (the #4910 ruling);
    # None = not computed (a read failed), never a guess. `next_run_at` is null
    # whenever `will_fire` is not true (services/schedule_fire_state.py).
    will_fire: Optional[bool] = Field(
        default=None,
        description=(
            "Whether this schedule will fire. False when a fixed, readable condition holds it "
            "(see held_by); null when that could not be worked out. "
            "Conditions decided at each fire are not predicted: the companion readiness gate, "
            "the agent's own pre-check, capacity, and the run itself failing."
        ),
    )
    held_by: Optional[Literal["schedule_disabled", "autonomy_off", "sync_frozen",
                              "workspace_unreachable", "agent_stopped"]] = Field(
        default=None,
        description="What holds the schedule, in the order a cron fire meets it; null when nothing does.",
    )
    will_fire_reason: Optional[str] = Field(
        default=None, description="A plain sentence with the next step, when will_fire is not true.")

    class Config:
        from_attributes = True


class ScheduleReviewed(BaseModel):
    """What a schedule's runs will do, as the person taking it over read it
    (#4281). Every field is required, null included, and is echoed verbatim
    from the `ScheduleResponse` the person reviewed: the take-over adopts
    exactly this, or nothing."""
    message: str
    allowed_tools: Optional[List[str]]
    model: Optional[str]
    validation_enabled: bool
    validation_prompt: Optional[str]


class ScheduleTakeOverRequest(BaseModel):
    """`POST /api/agents/{name}/schedules/{id}/take-over` (#4281).

    `expected_updated_at` is the reviewed response's `updated_at`, compared as
    an instant. `delivery` decides a delivery to another person's Workspace:
    `clear` removes it; `keep` keeps it only when `keep_delivery_to` repeats
    the address. A delivery to the taker's own Workspace needs neither."""
    expected_updated_at: datetime
    reviewed: ScheduleReviewed
    delivery: Optional[Literal["clear", "keep"]] = None
    keep_delivery_to: Optional[str] = None


class ScheduleTriggerRequest(BaseModel):
    """`POST /api/agents/{name}/schedules/{id}/trigger` (Run now). The body is
    optional.

    `expected_updated_at` is the `updated_at` of the schedule read the person
    reviewed, compared as an instant by the scheduler. A run that would have
    more access than the schedule's own runs carries the caller's access only
    with it; without it the run is the schedule's own. A version that no longer
    matches starts nothing (409 `schedule_changed_since_review`)."""
    expected_updated_at: Optional[datetime] = None


class ExecutionSummary(BaseModel):
    """Lightweight execution response for list views - excludes large text fields.

    Used by GET /api/agents/{name}/executions for fast list loading.
    Full details available via GET /api/agents/{name}/executions/{id}.
    """
    id: str
    schedule_id: str
    agent_name: str
    status: str
    started_at: datetime
    completed_at: Optional[datetime]
    duration_ms: Optional[int]
    message: str
    triggered_by: str
    # Observability fields (small)
    context_used: Optional[int] = None
    context_max: Optional[int] = None
    cost: Optional[float] = None
    # Origin tracking (small) - AUDIT-001
    source_user_id: Optional[int] = None
    source_user_email: Optional[str] = None
    source_agent_name: Optional[str] = None
    source_mcp_key_id: Optional[str] = None
    source_mcp_key_name: Optional[str] = None
    # Session resume (small) - EXEC-023
    claude_session_id: Optional[str] = None
    # Model selection (small) - MODEL-001
    model_used: Optional[str] = None
    # Fan-out linkage (small) - FANOUT-001
    fan_out_id: Optional[str] = None
    # Validation tracking (small) - VALIDATE-001
    business_status: Optional[str] = None  # pending_validation, validated, failed_validation, validation_unavailable, skipped
    validation_execution_id: Optional[str] = None
    # Auto-compact observability (Bundle B) - small JSON list
    compact_metadata: Optional[str] = None
    # Turn-integrity flags (#2467) - small JSON object; NULL = no evidence
    turn_integrity: Optional[str] = None
    # trinity-enterprise#754: the run went through without approval because its
    # requester is the approver (ent#752's `self_approved` record); and the caller
    # is that person. Booleans only — the email stays on the server.
    gate_self_approved: bool = False
    gate_self_approved_by_viewer: bool = False
    # #4891: the short reason of a failed run — its error's first line, at
    # most 200 characters — so a list of failures reads without one
    # get_execution_result per row. The full text stays on /executions/{id}.
    error: Optional[str] = None

    # EXCLUDED (large fields - fetch via /executions/{id}):
    # - response: Optional[str]      # Full response text
    # - error (full text): only its first line is on the row, above
    # - tool_calls: Optional[str]    # JSON array of tool calls
    # - execution_log: Optional[str] # Full Claude Code transcript

    class Config:
        from_attributes = True


class ExecutionResponse(BaseModel):
    """Full response model for execution data - includes all fields.

    Used by GET /api/agents/{name}/executions/{id} for single execution details.
    """
    id: str
    schedule_id: str
    agent_name: str
    status: str
    started_at: datetime
    completed_at: Optional[datetime]
    duration_ms: Optional[int]
    message: str
    response: Optional[str]
    error: Optional[str]
    triggered_by: str
    # Observability fields
    context_used: Optional[int] = None
    context_max: Optional[int] = None
    cost: Optional[float] = None
    tool_calls: Optional[str] = None
    execution_log: Optional[str] = None  # Full Claude Code execution transcript (JSON)
    # Origin tracking - AUDIT-001
    source_user_id: Optional[int] = None
    source_user_email: Optional[str] = None
    source_agent_name: Optional[str] = None
    source_mcp_key_id: Optional[str] = None
    source_mcp_key_name: Optional[str] = None
    # RETRY-001: a scheduler retry links to its chain's original execution.
    # The MCP server scopes a delegation's idempotency key to it (#3296), so a
    # retried scheduled run replays attempt 1's children instead of re-running.
    retry_of_execution_id: Optional[str] = None
    # Session resume - EXEC-023
    claude_session_id: Optional[str] = None
    # Model selection - MODEL-001
    model_used: Optional[str] = None
    # Fan-out linkage - FANOUT-001
    fan_out_id: Optional[str] = None
    # Validation tracking - VALIDATE-001
    business_status: Optional[str] = None
    validated_at: Optional[datetime] = None
    validation_execution_id: Optional[str] = None
    validates_execution_id: Optional[str] = None
    # Auto-compact observability (Bundle B)
    compact_metadata: Optional[str] = None
    # Turn-integrity flags (#2467) - small JSON object; NULL = no evidence
    turn_integrity: Optional[str] = None
    # ent#862: AAuth peer identity that triggered this execution (NULL for non-AAuth callers)
    a2a_caller_identity: Optional[str] = None
    # trinity-enterprise#754 — as on ExecutionSummary.
    gate_self_approved: bool = False
    gate_self_approved_by_viewer: bool = False
    # ent#1105: the project an edition attributed this execution to, present
    # only when the reader may see that project (the attribution seam's annotate).
    project_id: Optional[str] = None

    class Config:
        from_attributes = True


class WebhookStatusResponse(BaseModel):
    """Webhook configuration for a schedule.

    ent#77: `auth_enabled`/`has_secret` describe the optional HMAC signature
    layer. `signing_secret` is populated **only** in the response to a
    mint/rotate call — the plaintext secret is shown exactly once and never
    returned by GET or persisted in the clear.
    """
    schedule_id: str
    has_token: bool
    webhook_enabled: bool
    webhook_url: Optional[str] = None
    auth_enabled: bool = False
    has_secret: bool = False
    signing_secret: Optional[str] = None
    signature_header: Optional[str] = None  # header name to send the signature in


# =============================================================================
# Sessions Models (routers/sessions.py)
# =============================================================================


class CreateSessionRequest(BaseModel):
    """Optional body for POST /session. All fields optional."""

    subscription_id: Optional[str] = None


class SessionMessageRequest(BaseModel):
    """Body for the turn endpoint."""

    message: str = Field(..., min_length=1)
    model: Optional[str] = None
    timeout_seconds: Optional[int] = None
    # File attachments — same shape as ParallelTaskRequest.files (#364).
    # Images become vision blocks for the model; non-images are written
    # into the agent workspace and a "[File uploaded by X]: name (size)
    # saved to path" line is appended to the prompt so the agent can
    # `Read` them. (Phase 5.2 file-upload parity with Chat.)
    files: Optional[list] = None


# =============================================================================
# Settings Models (routers/settings.py)
# =============================================================================


class ApiKeyUpdate(BaseModel):
    """Request body for updating an API key."""
    api_key: str


class DefaultAgentRuntimeUpdate(BaseModel):
    """Request body for the instance default runtime (trinity-enterprise#1383)."""
    runtime: str = Field(max_length=64)


class OpenCodeDefaultModelUpdate(BaseModel):
    """Request body for the OpenCode default model; empty clears it."""
    model: str = Field(default="", max_length=200)


class ModelSourceConnect(BaseModel):
    """Request body for connecting a model source other than Claude
    (trinity-enterprise#1388). `api_key` is OpenRouter's, `base_url` is local's."""
    source: Literal["openrouter", "local"]
    model: str = Field(max_length=200)
    api_key: str = Field(default="", max_length=500)
    base_url: str = Field(default="", max_length=500)


class ApiKeyTest(BaseModel):
    """Request body for testing an API key."""
    api_key: str


class ResendKeyRequest(BaseModel):
    """Body for PUT and POST …/test on /api/settings/api-keys/resend (ent#582).

    ``from_address`` is the sender Resend must be willing to send from (a
    verified domain). Omitted → the address currently in force (setting →
    ``SMTP_FROM`` env) is kept and checked.
    """
    api_key: str
    from_address: Optional[str] = None


class SubscriptionTokenTest(BaseModel):
    """Body for POST /api/subscriptions/test (ent#582) — a token to validate
    BEFORE it is registered. Never persisted, never echoed."""
    token: str


class SubscriptionRegistration(SubscriptionCredential):
    """POST /api/subscriptions response: the subscription plus how many agents
    it just connected as the install's FIRST Claude credential (ent#582; 0
    otherwise). The first-run Claude step reads `connected_agents` as an int."""
    connected_agents: int = 0


class OpsSettingsUpdate(BaseModel):
    """Request body for updating ops settings."""
    settings: Dict[str, str]


class AutonomyDialUpdate(BaseModel):
    """The instance autonomy level (trinity-enterprise#641, P12).

    A closed vocabulary — L0/L1/L2/L3, canon `tandem-06-operations.md` §2.3 —
    validated at the boundary AND at the sink (`autonomy_dial_service.set_level`),
    because the generic `PUT /api/settings/{key}` would otherwise accept any
    string for a value whose whole meaning is its range (#1525, #506)."""
    level: str = Field(..., max_length=8)


class RetentionAcknowledge(BaseModel):
    """Approve one over-threshold retention prune (#1644).

    `window_days` is not advisory — the endpoint rejects (409) unless it matches
    the window actually in force, so an ack always names the deletion it authorizes.
    """
    key: str = Field(..., min_length=1, max_length=100)
    window_days: int = Field(..., ge=0, le=3650)



class SlackSettingsUpdate(BaseModel):
    """Request body for updating Slack settings."""
    client_id: str = None
    client_secret: str = None
    signing_secret: str = None


class SlackConnectRequest(BaseModel):
    """Request body for connecting Slack transport."""
    app_token: Optional[str] = None  # xapp-... for Socket Mode
    transport_mode: Optional[str] = None  # "socket" or "webhook"


class GitHubTemplateEntry(BaseModel):
    """A single GitHub template entry."""
    github_repo: str
    display_name: str = ""
    description: str = ""


class GitHubTemplatesUpdate(BaseModel):
    """Request body for updating GitHub templates."""
    templates: List[GitHubTemplateEntry]


class TemplateRegistryUpdate(BaseModel):
    """PUT body for the remote template registry (TMPL-002, ent#14).

    Partial update: an omitted field is left untouched (the
    `/api/settings/skills-library` shape), so an admin can flip the toggle
    without re-typing the URL. `url` is validated by
    `utils.url_validation.validate_template_registry_url` at the route — SSRF
    gating needs DNS resolution, which does not belong in a Pydantic model.
    """
    url: Optional[str] = None
    enabled: Optional[bool] = None


class AgentCreationAllowlistUpdate(BaseModel):
    """PUT body for `/api/settings/agent-creation-allowlist` (trinity-enterprise#591).

    The whole list, replacing the saved one; `[]` clears it (unbounded). Items
    are typed `Any` on purpose: every entry is judged by
    `template_source_policy.parse_entries`, so a non-string gets the same named,
    per-entry reason as a malformed source instead of Pydantic's generic 422.
    """
    entries: List[Any]


class AAuthSettingsUpdate(BaseModel):
    """PUT body for `/api/settings/aauth` (abilityai/trinity-enterprise#862).

    Partial: an omitted field is left untouched, so the panel sends only what
    the admin changed and a save never freezes an untouched value into a row
    (learnings 2026-09-29). `issuer` is validated at the service by the strict
    server-identifier rule; an empty string clears the stored one. Booleans are
    strict — `1` is refused, not stored as `true`.
    """
    model_config = ConfigDict(extra="forbid")

    enabled: Optional[StrictBool] = None
    issuer: Optional[str] = Field(default=None, max_length=260)
    prototype_enabled: Optional[StrictBool] = None
    # The Flow 5–6 knobs (ent#878 / ent#879), on this route rather than the
    # generic catch-all for the same reason as the issuer (cso F1).
    person_server: Optional[str] = Field(default=None, max_length=260)
    resource_allowlist: Optional[str] = Field(default=None, max_length=16 * 1024)


class McpUrlUpdate(BaseModel):
    """Request body for updating the MCP server URL."""
    url: str


class McpExternalAccessUpdate(BaseModel):
    """Request body for PUT /api/settings/mcp-external-access (trinity-enterprise#1101)."""
    enabled: StrictBool


class AgentQuotaUpdate(BaseModel):
    """Request body for updating per-role agent quotas."""
    max_agents_creator: Optional[str] = None
    max_agents_operator: Optional[str] = None
    max_agents_user: Optional[str] = None


# =============================================================================
# Setup Models (routers/setup.py)
# =============================================================================


class SetAdminPasswordRequest(BaseModel):
    """Request body for creating the admin account at first-time setup.

    `email` is **required** (trinity-enterprise#49): it becomes the admin's
    sign-in identity (login with email + password instead of the fixed 'admin')
    and is the contact used for the optional operator intake. The remaining
    operator-profile fields (company/name/role/use_case) stay optional and are
    only forwarded to the hosted intake endpoint when `consent_updates` is true.
    """
    password: str = Field(..., max_length=128)
    confirm_password: str = Field(..., max_length=128)
    # Required admin email — sign-in identity. Shape validated in the handler so
    # a typo / blank value yields a clean 400 (a missing field yields a 422).
    # #3004: under ADMIN_PASSWORD_SOURCE=instance-id the handler accepts a blank
    # value (AWS review: no PII required); the field itself stays required.
    email: str = Field(..., max_length=254)
    # #3004 (PROV-018): the EC2 instance ID, or the code from an emailed setup
    # link (trinity-enterprise#1312), checked only when
    # ADMIN_PASSWORD_SOURCE=instance-id and ignored otherwise.
    claim_code: Optional[str] = Field(None, max_length=64)
    # trinity-enterprise#1329: the registration-terms version the person
    # accepted on the setup page. Read only when a provider of registration
    # terms is registered and the claim is an emailed link; ignored otherwise.
    registration_terms_version: Optional[str] = Field(None, max_length=100)
    # Optional operator profile — all skippable; setup completes without them.
    company: Optional[str] = Field(None, max_length=200)
    name: Optional[str] = Field(None, max_length=200)
    role: Optional[str] = Field(None, max_length=200)
    use_case: Optional[str] = Field(None, max_length=500)
    # Affirmative, opt-in consent to occasionally receive security & product
    # updates. ONLY when true is anything submitted to the hosted intake.
    consent_updates: bool = False


# =============================================================================
# Sharing Models (routers/sharing.py)
# =============================================================================


class AccessPolicy(BaseModel):
    require_email: bool
    open_access: bool
    group_auth_mode: str = "none"  # 'none' or 'any_verified'


class AccessPolicyUpdate(BaseModel):
    require_email: bool
    open_access: bool
    group_auth_mode: str = "none"  # 'none' or 'any_verified'


class AccessRequestPriorContact(BaseModel):
    """The same channel identity seen before (trinity-enterprise#737), on an
    agent the viewer owns or administers: an earlier request (`approved` /
    `denied` / `pending`) or a verified chat link (`verified`)."""
    agent_name: str
    status: str
    email: Optional[str] = None


class AccessRequest(BaseModel):
    id: str
    agent_name: str
    email: str
    channel: str | None = None
    requested_at: str
    status: str
    # trinity-enterprise#737 — who asked, as the channel saw them. A field the
    # channel does not expose was never captured. `identity_captured` is False
    # for the public link (no channel identity) and for rows older than #737, so
    # the UI says so instead of showing a blank.
    requester_channel_id: Optional[str] = None
    requester_handle: Optional[str] = None
    requester_name: Optional[str] = None
    requester_chat_id: Optional[str] = None
    requester_thread_id: Optional[str] = None
    identity_captured: bool = False
    known_as: List[AccessRequestPriorContact] = []


class AccessRequestDecision(BaseModel):
    approve: bool


# =============================================================================
# Slack Models (routers/slack.py)
# =============================================================================


class SlackEventResponse(BaseModel):
    """Response to Slack events (always return 200)."""
    ok: bool = True
    challenge: Optional[str] = None


# =============================================================================
# Telegram Models (routers/telegram.py)
# =============================================================================


class TelegramWebhookResponse(BaseModel):
    ok: bool = True


class TelegramBindingResponse(BaseModel):
    agent_name: str
    bot_username: Optional[str] = None
    bot_id: Optional[str] = None
    webhook_url: Optional[str] = None
    bot_link: Optional[str] = None
    configured: bool = False
    group_count: int = 0
    warning: Optional[str] = None
    # ent#264: in-progress indicator toggle (default ON); None when unconfigured.
    progress_indicator_enabled: Optional[bool] = None
    # ent#1189: whether a Public URL is set, so the panel names the right fix.
    public_url_set: Optional[bool] = None


class TelegramConfigureRequest(BaseModel):
    bot_token: str


class TelegramTestRequest(BaseModel):
    chat_id: Optional[str] = None
    message: str = "Hello from Trinity! Your Telegram bot is configured correctly."


class TelegramGroupConfigResponse(BaseModel):
    id: int
    chat_id: str
    chat_title: Optional[str] = None
    chat_type: str = "group"
    trigger_mode: str = "mention"
    welcome_enabled: bool = False
    welcome_text: Optional[str] = None
    is_active: bool = True
    # ent#265: per-group consent for completion reports (default allow; the
    # model IS the field allowlist for the GET's `Response(**row)` build).
    allow_proactive: bool = True
    # ent#600: group conversation context — per-group toggle (default ON), the
    # honest status (all_messages / tagged_only / unconfirmed / off) with the
    # next action named, and the proof timestamp behind it.
    context_enabled: bool = True
    context_status: str = "unconfirmed"
    context_hint: Optional[str] = None
    last_untagged_seen_at: Optional[str] = None


class TelegramGroupConfigUpdateRequest(BaseModel):
    trigger_mode: Optional[str] = None
    welcome_enabled: Optional[bool] = None
    welcome_text: Optional[str] = None
    # ent#265: human-only arm — the router calls assert_person when set.
    allow_proactive: Optional[bool] = None
    # ent#600: human-only arm too — recording a group's conversation is a
    # privacy decision the owner makes, not one an agent grants itself.
    context_enabled: Optional[bool] = None


class TelegramGroupMessageRequest(IntentKeyFields):
    """Request model for proactive group messaging (Issue #349)."""
    message: str
    # Recorded as the first sender of an idempotency_key (ent#665); not a dedup key here.
    execution_id: Optional[str] = Field(default=None, max_length=200)


class TelegramProgressIndicatorRequest(BaseModel):
    """ent#264 — toggle the in-progress status indicator on a Telegram binding."""
    enabled: bool


class SlackChannelProactiveRequest(BaseModel):
    """ent#223 — toggle per-channel proactive consent on a Slack channel binding."""
    allow_proactive: bool


class SlackChannelMessageRequest(IntentKeyFields):
    """Request model for proactive Slack channel messaging (#350)."""
    message: str
    thread_ts: Optional[str] = None  # optionally reply in an existing thread
    # Recorded as the first sender of an idempotency_key (ent#665); not a dedup key here.
    execution_id: Optional[str] = Field(default=None, max_length=200)


# =============================================================================
# Users Models (routers/users.py)
# =============================================================================


class UserRoleUpdate(BaseModel):
    role: str


class ChangePasswordRequest(BaseModel):
    """`PUT /api/users/me/password` (#3825). Complexity is checked by the
    service with the rule first-run setup uses, so the reasons come back named."""
    current_password: str = Field(..., max_length=1024)
    new_password: str = Field(..., max_length=1024)
    # Also revoke the MCP API keys this person minted (user / ops / ops_write /
    # portal delegate scopes; never an agent's own key) and end their sign-ins from
    # apps (trinity-enterprise#1752). Opt-in: keys drive integrations.
    revoke_api_keys: bool = False


class ChangePasswordResponse(BaseModel):
    """A fresh session token for the caller: every OTHER session of the account
    is signed out by the change; MCP API keys are not sessions (see below). `other_sessions_signed_out` is False when the
    cutoff could not be written (Redis down) — reported, never assumed.
    `admin_env_stale` means `.env` still holds the old `ADMIN_PASSWORD`."""
    access_token: str
    token_type: str = "bearer"
    other_sessions_signed_out: bool
    admin_env_stale: bool
    # Person-minted API keys revoked by this change, and how many still work
    # (the cutoff does not reach keys — Settings → MCP Keys lists them).
    api_keys_revoked: int = 0
    api_keys_active: int = 0
    # Sign-ins from apps ended by this change; null when they could not be ended.
    apps_disconnected: Optional[int] = 0
    # trinity-enterprise#1753: sign-ins from apps that still work; None when unknown.
    apps_connected: Optional[int] = 0


class UpdateMyEmailRequest(BaseModel):
    email: str
    # trinity-enterprise#720: the 6-digit code sent to `email` by
    # `POST /api/users/me/email/code` — proof the caller holds the mailbox.
    # Optional only for the audited admin transition on an install that cannot
    # deliver mail; everywhere else a missing code is a 400.
    code: Optional[str] = None


class RequestEmailBindCodeRequest(BaseModel):
    """`POST /api/users/me/email/code` — send a bind code to a NEW address (ent#720)."""
    email: str


class UserPreferenceWrite(BaseModel):
    """Request body for `PUT /api/users/me/preferences/{key}` (trinity-enterprise#413).

    `base_updated_at` is REQUIRED and tri-state by omission being an error:
    `null` = "insert only — I believe no row exists" (409 if one does), a
    string = "replace only if the row still carries this `updated_at`" (409
    otherwise). There is no unconditional client write: every save states what
    it believes the server holds, so an older tab cannot silently overwrite a
    newer save. The 409 detail carries the live record.
    """
    model_config = ConfigDict(extra="forbid")

    value: Dict[str, Any]
    base_updated_at: Optional[str] = Field(..., max_length=64)


class UserPreferenceRecord(BaseModel):
    """One stored preference (trinity-enterprise#413)."""
    key: str
    value: Dict[str, Any]
    updated_at: str


class UserPreferencesResponse(BaseModel):
    """`GET /api/users/me/preferences` — every stored key of the caller."""
    preferences: Dict[str, UserPreferenceRecord]


# =============================================================================
# Voice Models (routers/voice.py)
# =============================================================================


class VoiceStartRequest(BaseModel):
    session_id: Optional[str] = None  # Existing chat session to continue
    voice_name: Optional[str] = None  # Gemini voice name (e.g. "Kore", "Puck")
    workspace_mode: bool = False       # Enable canvas panel tools


class VoiceStartResponse(BaseModel):
    voice_session_id: str
    websocket_url: str
    chat_session_id: str
    # trinity-enterprise#595: the voice socket's single-use credential, sent as
    # its first frame; `websocket_url` never carries one.
    websocket_ticket: str
    websocket_ticket_expires_in: int


class VoiceStopRequest(BaseModel):
    voice_session_id: str


class VoiceStopResponse(BaseModel):
    transcript: list
    messages_saved: int
    duration_seconds: float


# =============================================================================
# Voip Models (routers/voip.py)
# =============================================================================


class VoipConfigureRequest(BaseModel):
    account_sid: str
    auth_token: str
    from_number: str
    daily_call_cap: Optional[int] = None


class VoipBindingResponse(BaseModel):
    agent_name: str
    configured: bool
    account_sid: Optional[str] = None
    from_number: Optional[str] = None
    daily_call_cap: Optional[int] = None
    display_name: Optional[str] = None
    enabled: Optional[bool] = None


class VoipCallRequest(IntentKeyFields):
    to_number: str
    context: Optional[str] = None
    process_transcript: bool = True
    # Effect-scoped idempotency (#1084): a re-delivery of the same turn replays
    # the original call instead of placing a second PSTN call. Fail-open absent.
    execution_id: Optional[str] = Field(default=None, max_length=200)
    dedup_label: str = Field(default="", max_length=200)


class VoipEnabledRequest(BaseModel):
    enabled: bool


# =============================================================================
# Webhooks Models (routers/webhooks.py)
# =============================================================================


CONTEXT_MAX_CHARS = 4000


class WebhookTriggerRequest(BaseModel):
    """Optional body for a webhook trigger call."""
    context: Optional[str] = Field(
        default=None,
        description="Additional context appended to the schedule message.",
        max_length=CONTEXT_MAX_CHARS,
    )
    metadata: Optional[dict] = Field(
        default=None,
        description="Arbitrary key/value metadata stored on the execution record.",
    )


# =============================================================================
# Whatsapp Models (routers/whatsapp.py)
# =============================================================================


class WhatsAppBindingResponse(BaseModel):
    agent_name: str
    configured: bool = False
    account_sid: Optional[str] = None
    from_number: Optional[str] = None
    messaging_service_sid: Optional[str] = None
    display_name: Optional[str] = None
    is_sandbox: bool = False
    webhook_url: Optional[str] = None
    warning: Optional[str] = None


class WhatsAppConfigureRequest(BaseModel):
    account_sid: str
    auth_token: str
    from_number: str
    messaging_service_sid: Optional[str] = None


class WhatsAppTestRequest(BaseModel):
    to_number: Optional[str] = None
    message: str = "Hello from Trinity! Your WhatsApp integration is configured correctly."


# ============================================================================
# Skill Sources (ent#237 — multi-source skills library)
# ============================================================================

def _clean_skill_source_text(v: str) -> str:
    """Shared `name`/`ref` rule for the source bodies: stripped, non-blank, no
    control characters."""
    v = v.strip()
    if not v:
        raise ValueError("must not be blank")
    if any(ord(c) < 32 or ord(c) == 127 for c in v):
        raise ValueError("must not contain control characters")
    return v


class SkillSourceCreate(BaseModel):
    """Register a skills repo as a source.

    `is_default` is absent by design: the bundled community source is seeded at
    fresh install and there can be only one, so an API caller never sets the
    flag. Its trust posture (tag-pinned, ours to bump) is not a property a
    caller should be able to claim for an arbitrary repo.
    """
    name: str = Field(..., min_length=1, max_length=100)
    url: str = Field(..., min_length=1, max_length=500)
    ref: str = Field("main", min_length=1, max_length=200)
    # 'branch' tracks a moving head; 'tag' pins and REFUSES a moved tag. An
    # operator syncing a repo whose write access they do not fully control
    # should pin (ent#237 AC#5).
    ref_type: Literal["branch", "tag"] = "branch"
    enabled: bool = True
    # trinity-enterprise#692: optional, so an omitted priority keeps the
    # db layer's custom-source default and the Settings panel is unchanged.
    priority: Optional[int] = Field(None, ge=1, le=10000)

    @field_validator("name", "ref")
    @classmethod
    def _no_control_chars(cls, v: str) -> str:
        return _clean_skill_source_text(v)


class SkillSourceApply(BaseModel):
    """Register-or-update a source keyed on its repository URL (trinity-enterprise#692).

    Body of `POST /api/skills/sources/apply` — the idempotent form a declared
    source (and the MCP `register_skill_source` tool) re-applies. Only `url` is
    required; every other field is applied only when it is NAMED, so a re-apply
    that omits `ref_type` does not reset it. `is_default` is absent for the
    same reason as on `SkillSourceCreate`.
    """
    url: str = Field(..., min_length=1, max_length=500)
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    ref: Optional[str] = Field(None, min_length=1, max_length=200)
    ref_type: Optional[Literal["branch", "tag"]] = None
    enabled: Optional[bool] = None
    priority: Optional[int] = Field(None, ge=1, le=10000)

    @field_validator("name", "ref")
    @classmethod
    def _no_control_chars(cls, v: Optional[str]) -> Optional[str]:
        return v if v is None else _clean_skill_source_text(v)


class SkillSourceUpdate(BaseModel):
    """Patch a source. Every field optional; omitted fields are untouched.

    `is_default` is not patchable — promoting a custom source would change its
    trust posture without changing where it points (enforced in the db layer
    too, so an added field here cannot silently start working).
    """
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    url: Optional[str] = Field(None, min_length=1, max_length=500)
    ref: Optional[str] = Field(None, min_length=1, max_length=200)
    ref_type: Optional[Literal["branch", "tag"]] = None
    enabled: Optional[bool] = None
    priority: Optional[int] = Field(None, ge=1, le=10000)


class SkillsLibrarySourceStatus(BaseModel):
    """One source's entry in the PUBLIC library-status projection (ent#334).

    Every field the service emits per source EXCEPT `url`. Repo URLs are
    admin-sensitive by ent#237's own classification — that is why
    `GET /skills/sources` is `require_admin` + `reject_agent_principal` — but
    `GET /skills/library/status` is open to any authenticated user (and to
    agent-scoped keys, deliberately: the per-agent Skills tab and the MCP tool
    both read it). Emitting the URL there handed the admin-gated value to
    exactly the callers the gate excludes.
    """
    id: str
    name: str
    ref: Optional[str] = None
    ref_type: Optional[str] = None
    is_default: bool = False
    enabled: bool = True
    priority: Optional[int] = None
    cloned: bool = False
    # ent#332: resolved layout root; null until the source has been cloned.
    skills_root: Optional[str] = None
    layout_conflict: bool = False
    last_sync: Optional[str] = None
    last_sync_status: Optional[str] = None
    # #5017: no commit has been synced for `ref` yet — the source was never
    # synced (a fresh install's seed), or its checkout is from an earlier
    # target (a retarget or the bundled-pin follow). `last_sync_status` then
    # reads `pending` rather than `never` (`failed` is kept, with the flag).
    sync_pending: bool = False
    commit_sha: Optional[str] = None
    skill_count: int = 0
    # `last_error` is deliberately NOT here (ent#334, found by /cso).
    #
    # It carries git's own failure text, which routinely echoes the remote
    # URL — and the URL the clone path uses is `_authenticated_url`'s, with a
    # PAT spliced in. `skill_source_clone.redact()` scrubs it on the way in,
    # but that scrubber under-matches a double-`@` authority (ent#347), which
    # is exactly the shape `_authenticated_url` produces when the stored URL
    # ALREADY carries userinfo — and that combination reliably fails auth, so
    # the failing branch is the guaranteed one.
    #
    # Dropping the field here costs nothing: its only consumer is
    # `SkillSourcesPanel.vue`, which reads the admin-gated
    # `GET /api/skills/sources` (raw dict, field intact). So the operator who
    # needs the error still sees it, and a caller who should not see repo
    # URLs cannot reach one through an error string. Do not add it back to
    # this projection to "help" a non-admin surface debug a sync.


class FleetReinjectSummary(BaseModel):
    """The last fleet re-inject, COUNTS ONLY (trinity-enterprise#692).

    An allow-list, like the model below: the stored report also carries a
    per-agent `failures` map (agent names + error text, which can embed library
    paths), and that stays on the admin routes. What every reader may see is
    whether a re-inject ran, against which commit, and how it went in numbers —
    enough for whoever ran a sync to read the consequence of it.
    """
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    trigger: Optional[str] = None
    commit_sha: Optional[str] = None
    agents_total: int = 0
    agents_injected: int = 0
    agents_skipped: int = 0
    agents_failed: int = 0


class SkillsLibraryStatus(BaseModel):
    """PUBLIC projection of `skill_service.get_library_status()` (ent#334).

    **This model exists to be an allow-list, and that is the whole point** —
    do not replace it with the raw dict, and do not add fields to it
    reflexively. FastAPI serialises through an explicitly-constructed model, so
    anything the service starts returning that is not named here is invisible
    over REST until someone deliberately adds it. Fail-closed: the next
    sensitive field the service grows leaks nothing by default. Same idiom, and
    same reason, as `response_model=List[SkillInfo]` on `GET /skills/library`.

    Omitted on purpose: the flat `url` and the per-source `url`. Those are the
    admin-sensitive value — ent#237 classes source repo URLs that way, which is
    why `GET /skills/sources` is `require_admin` + `reject_agent_principal` —
    and this route is open to every authenticated caller including agent-scoped
    keys.

    `branch` and `commit_sha` are deliberately KEPT. They are a ref name and a
    commit hash, not credentials and not a repo identity, and the Library
    header renders both. Dropping them was considered and cut: it would have
    been a second, unrelated behaviour change riding a security fix. If a
    reason to drop them appears later it belongs in its own issue.

    `configured` and `cloned` are load-bearing, not decoration: the frontend
    stores derive their empty-state discriminator from them
    (`stores/skillsLibrary.js` → `emptyReason === 'not_cloned'`,
    `stores/skills.js` gates on `configured`). Dropping either turns a
    configured-but-unsynced library into a wrong "no library" empty state.
    """
    configured: bool = False
    cloned: bool = False
    sources: List[SkillsLibrarySourceStatus] = Field(default_factory=list)
    source_count: int = 0
    enabled_source_count: int = 0
    skill_count: int = 0
    multi_file_count: int = 0
    shadowed_count: int = 0
    last_sync: Optional[str] = None
    last_sync_status: Optional[str] = None
    last_sync_error: Optional[str] = None
    # Legacy flat fields (first source in resolution order). Not URLs.
    branch: Optional[str] = None
    commit_sha: Optional[str] = None
    # trinity-enterprise#692: counts only — see `FleetReinjectSummary`.
    last_fleet_reinject: Optional[FleetReinjectSummary] = None


class SkillAssignmentAgent(BaseModel):
    """One agent holding a skill, as it leaves `GET /api/skills/assignments`.

    An allow-list for the same reason as `SkillsLibraryStatus` above (ent#334):
    the db layer selects from `agent_ownership`, whose columns include
    subscription ids, resource limits and encrypted-credential pointers. Naming
    the two fields that may leave makes the next column added to that table
    fail-closed instead of shipping by default.

    `display_label` is the ent#181 human-facing name; NULL means the UI renders
    the slug. It discloses nothing new — `GET /api/agents` already serves it for
    exactly the set this endpoint is scoped to.
    """
    name: str
    display_label: Optional[str] = None


class SkillAssignmentsResponse(BaseModel):
    """Fleet-wide skill→agents map for the Library's Skills tab (ent#384).

    `scope` is not decoration. An empty `assignments` map is ambiguous on its
    own — it means either "nobody holds anything" or "you can see no agents" —
    and a UI that guesses tells a `role=user` with no agents that a skill held
    by forty agents has no holders. `all` (admin, unfiltered) vs `accessible`
    (owned ∪ shared) lets the client word the zero honestly: "no agents yet"
    only under `all`, "none of your agents" under `accessible` — which is true
    whether the caller has zero agents or zero assignments among them, so no
    count of the accessible set is needed and none is sent.
    """
    assignments: Dict[str, List[SkillAssignmentAgent]] = Field(default_factory=dict)
    scope: str = "accessible"
    # ent#386 — the agents this caller may assign TO, which is a strictly
    # different set from the holders above: holders are owned ∪ shared, while
    # the skill write routes are owner-or-admin. A shared agent therefore shows
    # as a holder and is correctly absent here. Server-computed rather than
    # derived client-side, because deriving it client-side means a second copy
    # of an authorization predicate, free to drift from the one the write route
    # enforces. Ghosts excluded, exactly as in `assignments`.
    assignable_agents: List[SkillAssignmentAgent] = Field(default_factory=list)


# ============================================================================
# Outbound A2A calls (#736)
# ============================================================================

class A2ACallRequest(BaseModel):
    """Body for `POST /api/agents/{name}/a2a/call` (#736).

    Note what is NOT here: a URL. The target is an `endpoint` **reference** — an
    id or the operator-facing name of a pre-registered endpoint — resolved
    server-side. The issue's filed AC asked for `agent_card_url`, and it is
    rejected: an agent's parameters are LLM-generated and prompt-injectable, so
    a URL parameter would turn any document the agent reads into a lever on a
    credentialed server-side request from inside the platform network. See
    requirements mcp.md §32.5 FR-1.

    There is likewise no `stream` field. A parameter that is accepted and
    silently does not stream is a lie in a schema agents read (§32.5 FR-6).
    """
    model_config = ConfigDict(extra="forbid")

    endpoint: str = Field(
        ..., min_length=1, max_length=200,
        description="Id or name of a pre-registered outbound A2A endpoint.",
    )
    message: str = Field(..., min_length=1, max_length=100_000)
    dedup_label: str = Field(
        ..., min_length=1, max_length=200,
        description=(
            "A distinct label per call within this turn. REQUIRED: the effect "
            "guard keys on the endpoint + conversation ids, never the message "
            "body, so without a distinct label a second question to the same "
            "endpoint in one execution would replay the FIRST answer."
        ),
    )
    context_id: Optional[str] = Field(default=None, max_length=200)
    task_id: Optional[str] = Field(default=None, max_length=200)
    execution_id: Optional[str] = Field(default=None, max_length=200)


class SkillManagerHolder(BaseModel):
    """One agent holding the skill-management capability (trinity-enterprise#596)."""
    agent_name: str
    granted_by: str
    granted_at: str


class SkillManagersResponse(BaseModel):
    """`GET /api/skills/managers` — the agents an admin has let change skills.

    The ruling makes this the whole list: every agent NOT here is refused when it
    tries to change any agent's skills, its own included. Humans and the system
    agent are not listed because they never needed a grant.
    """
    capability: str
    holders: List[SkillManagerHolder] = Field(default_factory=list)


class SkillManagerGrantRequest(BaseModel):
    """`PUT /api/agents/{agent_name}/skill-manager` — grant (true) or revoke (false)."""
    granted: bool


class CapabilityGrantRequest(BaseModel):
    """`PUT /api/agents/{agent_name}/capability-grants/{capability}` (ent#164)."""
    granted: bool


class AgentCapabilityGrant(BaseModel):
    """One capability on one agent, for its Settings (ent#164 / ent#756)."""
    capability: str
    granted: bool
    granted_by: Optional[str] = None
    granted_at: Optional[str] = None


class AgentCapabilityGrants(BaseModel):
    agent_name: str
    grants: List[AgentCapabilityGrant]


class SkillManagerGrantResult(BaseModel):
    """What the grant route did. `changed` is False on an idempotent repeat."""
    agent_name: str
    capability: str
    granted: bool
    changed: bool


class A2ATaskRequest(BaseModel):
    """Body for `POST /api/agents/{name}/a2a/task` — poll a remote task (#736)."""
    model_config = ConfigDict(extra="forbid")

    endpoint: str = Field(..., min_length=1, max_length=200)
    task_id: str = Field(..., min_length=1, max_length=200)


class A2ACallResponse(BaseModel):
    """Allowlisted outbound-call result (#736).

    An allowlist, not a filtered dump: the remote controls its response, so the
    fields that reach the calling agent are enumerated here and nothing else
    crosses — never the raw body, never request headers, never the resolved URL.
    """
    success: bool = True
    state: str
    text: Optional[str] = None
    task_id: Optional[str] = None
    context_id: Optional[str] = None
    truncated: bool = False
    protocol_version: str = "0.3"
    endpoint: str
    replayed: bool = False


class A2ATrustedNetworksUpdate(BaseModel):
    """trinity-enterprise#838 — the admin's outbound A2A endpoint allowlist
    (outbound-only since trinity-enterprise#885).

    `entries` replaces the whole list (CIDRs, exact host names, or `*.domain`);
    `[]` turns the allowance off. Validation lives in
    `services/a2a_trusted_networks.py`.
    """
    entries: List[str] = Field(default_factory=list, max_length=32)


class A2AOutboundEndpointUpsert(BaseModel):
    """Body for the admin OSS endpoint registry (#736 §32.5 FR-2).

    `credentials` is WRITE-ONLY: it is accepted here and never returned by any
    read. Omitting it on an update leaves an existing secret in place (so an
    operator can repoint or rename without re-typing something they may not
    have); `clear_credentials` removes it.

    `credential_kind` (#3185) LABELS that same slot — `payment_token` makes the
    credential ride as x402 payment (the `x402.payment.payload` metadata plus
    the `payment-signature` header) **in addition to** `Authorization: Bearer
    …`, which every credentialed call still carries. It is optional in both
    directions: omitted with a new credential the store infers it from the
    value, and sent alone it re-labels a credential already stored.
    """
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=200)
    url: str = Field(..., min_length=1, max_length=2048)
    credentials: Optional[SecretStr] = Field(default=None)
    clear_credentials: bool = False
    # ent#623: None = keep the stored scheme (a new endpoint defaults to bearer).
    auth_scheme: Optional[Literal["bearer", "aauth"]] = None
    credential_kind: Optional[Literal["api_key", "payment_token"]] = Field(
        default=None,
        description=(
            "What the credential slot holds. Omit it and the kind is inferred "
            "from the value (an x402 payload → payment_token, otherwise "
            "api_key); send it alone to re-label a stored credential."
        ),
    )

    @model_validator(mode="after")
    def _kind_needs_a_credential_to_describe(self) -> "A2AOutboundEndpointUpsert":
        """Refuse `credential_kind` together with `clear_credentials`.

        The two are contradictory instructions about one slot: whichever the
        store honoured, the caller would be told their write succeeded while
        believing the other happened — and "a payment token is registered here"
        is precisely the belief that makes the next 402 unreadable. Refused at
        the boundary with a named reason, and it never echoes the credential
        (`error_handlers.validation_error_without_input` strips `input`, which is
        what keeps a 422 on this model from relocating the ent#109 leak).
        """
        if self.credential_kind is not None and self.clear_credentials:
            raise ValueError(
                "Pass either credential_kind or clear_credentials, not both — "
                "clearing the credential also drops the kind that described it."
            )
        return self

    @field_validator("credentials")
    @classmethod
    def _validate_credential(cls, v: Optional[SecretStr]) -> Optional[SecretStr]:
        """Reject a header-unsafe credential — the same guard, for the same
        reason, as `_validate_pat_secret` (ent#109).

        This value becomes an `Authorization: Bearer …` header on the outbound
        POST, and h11 rejects an illegal header value by **echoing it**. A
        credential carrying a stray line break — the routine paste artifact —
        would therefore reappear inside the transport error the calling agent
        reads and the backend logs. `error_handlers.validation_error_without_input`
        strips Pydantic's `input` from every 422, so refusing here does not move
        the leak into the rejection.
        """
        if v is None:
            return None
        raw = v.get_secret_value().strip()
        if not raw:
            return None
        if not _PAT_SAFE_RE.match(raw):
            # Never echo the value — that is the leak this guard prevents.
            raise ValueError(
                "credentials contains characters that are not valid in an HTTP "
                "header (whitespace, line breaks or control characters). Paste "
                "the token again without surrounding whitespace."
            )
        return SecretStr(raw)


class FirstRunState(BaseModel):
    """First-run state for the front-desk surface (ent#319, epic ent#54).

    `first_run` stays true while every agent the caller can see is one Trinity
    seeded on their behalf — seeding (ent#124) made "zero agents" permanently
    false, so the surface it used to gate needed a predicate that survives it.
    `demo_agent` is the seeded agent the "Show me" door opens, or None when the
    install seeded nothing (seeding disabled) and there is nothing to show yet.
    """
    first_run: bool
    seeded_agents: List[str] = []
    own_agent_count: int = 0
    demo_agent: Optional[str] = None
    # trinity-enterprise#1408: the seeded company brain (Cornelius) when the
    # caller can see it, else None. The assistant puts it on the Claude
    # credential connected in the first session; the examples stay as they are.
    brain_agent: Optional[str] = None
    # trinity-enterprise#1416: the seeded agents that are the person's team from
    # the start (the Company Brain and the Chief of Staff) — still "seeded" for
    # `first_run`, but never an example to hide. Present and visible ones only.
    core_agents: List[str] = []
    # trinity-enterprise#1416: this install's first seed ran under the version
    # that seeds the core pair (the persisted Chief of Staff verdict). Only then
    # does the Grid open on the new first-load arrangement; an existing install
    # with nothing saved keeps the old default placement. None = not known yet
    # (the verdict is not recorded, or unreadable): the browser then shows the
    # old placement WITHOUT saving it and asks again.
    fresh_install: Optional[bool] = None
    # A short opaque mark of this install: the browser remembers "setup closed"
    # against it, so a fresh install at the same address offers setup again.
    install: Optional[str] = None


class BrainState(BaseModel):
    """The company brain's state, for the assistant (trinity-enterprise#1409).

    `agent` is the seeded Cornelius when the caller can see it, else None and
    `state` is `absent`. Otherwise `state` is `not_set_up` (no setup marker),
    `ready` (the template's setup finished) or `unknown` (the agent could not be
    read: stopped, or unreachable). `notes` counts the person's notes in the
    vault, scaffold excluded; None when it could not be counted.
    """
    agent: Optional[str] = None
    state: str
    notes: Optional[int] = None


# =============================================================================
# Recorded metric points (trinity-enterprise#478)
# =============================================================================

# The batch caps. Both are checked at two levels — Pydantic bounds the point
# COUNT, the route bounds the encoded BYTES — because 1000 points × 10
# dimensions × 128 characters is ~1.4 MB of legal input, so a point cap alone
# is not a size cap.
METRIC_BATCH_MAX_POINTS = 1000
METRIC_BATCH_MAX_BYTES = 2 * 1024 * 1024
METRIC_DIM_VALUE_MAX_LEN = 128
METRIC_TS_FUTURE_SKEW_SECONDS = 300
# A `value` that is text is a LABEL, not a document. Unbounded, a single legal
# point could carry the whole 2 MiB batch budget in one field, and a `status`
# label has a 64-character domain anyway — 1024 is deliberately far above any
# honest label so the refusal reads as "this is not a label" rather than as a
# limit an author has to design around (ent#478 I1).
METRIC_VALUE_TEXT_MAX_LEN = 1024


class MetricPointIn(BaseModel):
    """One observation on the wire — the frozen shape for ent#478/#479/#536.

    Read and write use the SAME shape: what an agent records here is what
    ent#479's history returns and what a canvas `chart`/`kpi` payload binds to.
    `value` is `float | str` because `status` metrics observe a label, not a
    number; the validator below is what stops Pydantic's union coercion from
    turning `True` into `1.0` or accepting `NaN` (both measured).
    """

    metric: str = Field(
        ..., pattern=r"^[a-z][a-z0-9_]{0,63}$",
        description="A metric name declared in the agent's template.yaml",
    )
    value: Union[float, str] = Field(
        ...,
        description=(
            f"A finite number, or a declared status label "
            f"(at most {METRIC_VALUE_TEXT_MAX_LEN} characters)"
        ),
    )
    ts: Optional[str] = Field(
        None, max_length=64,
        description="RFC 3339 with an explicit offset; defaults to server now",
    )
    dims: Optional[Dict[str, str]] = Field(
        None, max_length=10,
        description="Declared dimension keys → string labels",
    )

    model_config = ConfigDict(allow_inf_nan=False)

    @field_validator("value", mode="before")
    @classmethod
    def _reject_coercions(cls, v):
        # `bool` is an `int` subclass, so it must be rejected BEFORE the union
        # ever sees it — otherwise `True` records as the number 1.0 and nothing
        # downstream can tell it from a real observation. Non-finite floats are
        # rejected here too: SQLite stores NaN as NULL and PostgreSQL stores it
        # as NaN, so the same batch means two different things per dialect.
        if isinstance(v, bool):
            raise ValueError("value must be a number or a string, not a boolean")
        if isinstance(v, float) and not math.isfinite(v):
            raise ValueError("value must be a finite number")
        return v


class MetricPointsBatch(BaseModel):
    """A `record_metrics` batch — all-or-nothing, idempotent."""

    points: List[MetricPointIn] = Field(
        ..., min_length=1, max_length=METRIC_BATCH_MAX_POINTS)
    idempotency_key: Optional[str] = Field(
        None, max_length=128,
        description="Batch key; the `Idempotency-Key` header wins over it",
    )
    execution_id: Optional[str] = Field(
        None, max_length=128,
        description=(
            "The turn this batch belongs to. Provenance only — the backend "
            "confirms it belongs to this agent and stores NULL if it does not"
        ),
    )


class MetricPointAccepted(BaseModel):
    """What the store made of one accepted point."""

    index: int
    ts: str
    idempotency_key: str


class MetricPointsResult(BaseModel):
    """The 201 body. `recorded`, `deduplicated` and `corrected` are separate
    counts on purpose: an honest "we already had this" is not a failure and
    must not read as a success that wrote something, and a restated row
    (ent#729) is neither of the two.

    `corrected` defaults to 0 so an idempotency snapshot stored before it
    existed still replays (`MetricPointsResult(**snapshot, replayed=True)`)."""

    success: bool = True
    agent_name: str
    recorded: int
    deduplicated: int
    corrected: int = 0
    replayed: bool = False
    points: List[MetricPointAccepted] = []


# ============================================================================
# Objective ↔ metric join (trinity-enterprise#666)
# ============================================================================
# The model IS the contract. `read_objective_join` returns a dict and the route
# returns it unchanged; a key-parity test asserts these models carry exactly
# the keys the service produces, so an additive service field fails the build
# here instead of being silently filtered out of the response (2026-07-27).


class ObjectiveMetricGap(BaseModel):
    """Position of `actual` relative to `target`, given direction — NEVER pace.

    `behind` means the number is on the wrong side of the target right now; it
    says nothing about whether the agent is late against `by`. `off_target` is
    the `hold` arm's only failure word, because a value that should be held has
    no good side to be on.
    """

    status: str  # behind | on_target | ahead | off_target | not_computable
    delta: Optional[float] = None
    reason: Optional[str] = None


class ObjectiveFindingRef(BaseModel):
    """The finding attached to one metric row, so a card never renders a blank
    where a number was expected."""

    code: str
    message: str


class ObjectiveFinding(BaseModel):
    """A finding in the flat list — the same sentence, plus where it came from."""

    code: str
    objective_id: Optional[str] = None
    metric: Optional[str] = None
    path: Optional[str] = None
    message: str


class ObjectiveMetricRead(BaseModel):
    """One metric of one objective: target from the file, everything else from
    the registry and the point store."""

    name: str
    #: `primary` for an entry of the objective's `metrics:`, `guard` for one of
    #: its `guard_metrics:` (ent#731) — a number that must not move, always
    #: judged as a hold and counted in `summary.guards`, never in the buckets.
    role: str = "primary"  # primary | guard
    target: Optional[float] = None
    #: A non-numeric target (a status label, a phrase) kept verbatim and
    #: bounded, so the card can show what the author wrote even though no gap
    #: can be computed from it.
    target_text: Optional[str] = None
    tolerance: Optional[float] = None
    by: Optional[str] = None
    horizon: Optional[str] = None
    #: What the objective file itself wrote (`up` / `down` / `hold`), kept
    #: verbatim so an author can see the word they typed beside the resolved
    #: one.
    objective_direction: Optional[str] = None
    declared: bool
    #: Declared by the OWNING role's agent, not by this one — a supporting
    #: agent cannot fix that and must not be told to.
    declared_elsewhere: bool
    #: The granted agent whose registry and point store supplied this row's
    #: number (ent#727) — set only when this agent does not declare the metric
    #: and exactly one agent it holds an `agent_permissions` grant on does.
    served_by: Optional[str] = None
    #: The REGISTRY's vocabulary and nothing else — `up_good` | `down_good` |
    #: `neutral` | `null` — so a direction-aware formatter needs no fourth
    #: case. An objective's declared `hold` resolves to `neutral`; what tells
    #: it apart from a registry that never said is `direction_source`, not a
    #: fourth value.
    direction: Optional[str] = None
    direction_source: str = "none"  # registry | objective | none
    unit: Optional[str] = None
    type: Optional[str] = None
    label: Optional[str] = None
    actual: Optional[Union[float, str]] = None
    last_point_at: Optional[str] = None
    stale: bool = False
    freshness: Optional[str] = None
    stale_after: Optional[str] = None
    gap: ObjectiveMetricGap
    finding: Optional[ObjectiveFindingRef] = None


class ObjectiveRead(BaseModel):
    """One objective this agent owns or supports (framework §3.4)."""

    id: str
    path: str
    schema_version: Optional[str] = None
    statement: Optional[str] = None
    # ent#843: optional plain-language heading for client screens.
    client_heading: Optional[str] = None
    horizon: Optional[str] = None
    status: str = "active"
    owner: Optional[str] = None
    review_by: Optional[str] = None
    owned: bool
    supporting: bool
    metrics: List[ObjectiveMetricRead] = []
    #: True when `metrics:` or `guard_metrics:` held more entries than the
    #: per-list cap (each list has its own, ent#731).
    metrics_truncated: bool = False


class CanonRoleRead(BaseModel):
    """One seat the agent's canon defines — `<canon>/roles/<id>.yaml`
    (trinity-enterprise#817). `error` names why the file could not be read."""

    id: str
    title: Optional[str] = None
    updated: Optional[str] = None
    path: Optional[str] = None
    error: Optional[str] = None


class CanonRolesRead(BaseModel):
    """The seats an agent's canon defines (trinity-enterprise#817). An empty
    list always carries `unavailable` or `reason` and a `message`, never a blank."""

    agent_name: str
    canon_root: Optional[str] = None
    roles: List[CanonRoleRead] = []
    unavailable: Optional[str] = None
    reason: Optional[str] = None
    message: Optional[str] = None
    truncated: bool = False


class ObjectiveRoleRead(BaseModel):
    """The seat the agent owns objectives through (trinity-enterprise#812) —
    from Trinity's record, not from `x-role`. `null` when it has none; it can
    still support an objective by name.

    `case`: `holds` (the agent holds the seat itself), `serves` (a companion —
    its assigned people's seats, primary first) or `none`. `seats` is every
    seat it owns through; `id`/`path` name the first.
    """

    id: Optional[str] = None
    path: Optional[str] = None
    case: Optional[str] = None
    seats: List[str] = []


class ObjectiveJoinSource(BaseModel):
    """What was actually read, so "no objectives" can be told from "not read".

    `objectives_listed` / `objectives_scanned` / `objectives_unscanned` are
    separate because the filter runs AFTER the read: a shared fleet canon can
    hold more files than the scan bound, and silently keeping the first N is
    how an agent's own objective disappears. `objectives_skipped` counts the
    `*.yaml` whose NAME this read refuses (a space, a non-ASCII character), so
    a file that is there but unfetchable cannot look like a file that is not
    there; it carries an `objective_file_skipped` finding naming one.
    """

    template: str = "skipped"  # read | not_found | unreadable | invalid | skipped
    #: read | absent | unreadable | timeout | skipped — `timeout` is the
    #: fan-out's wall-clock budget, an agent answering too slowly to join.
    objectives_dir: str = "skipped"
    objectives_listed: int = 0
    objectives_scanned: int = 0
    objectives_unscanned: int = 0
    objectives_skipped: int = 0
    objectives_truncated: bool = False


class ObjectiveJoinGuardSummary(BaseModel):
    """Guard rows (ent#731), counted apart. A guard is a hold, so it is never
    behind or ahead."""

    total: int = 0
    on_target: int = 0
    off_target: int = 0
    not_computable: int = 0
    stale: int = 0


class ObjectiveJoinSummary(BaseModel):
    """Counts a consumer can act on without walking the rows. Every count but
    `objectives` and `guards` is over PRIMARY rows only."""

    objectives: int = 0
    metrics: int = 0
    behind: int = 0
    ahead: int = 0
    on_target: int = 0
    off_target: int = 0
    not_computable: int = 0
    stale: int = 0
    undeclared: int = 0
    declared_elsewhere: int = 0
    #: Rows whose number came from a granted agent (`served_by`, ent#727).
    served_elsewhere: int = 0
    guards: ObjectiveJoinGuardSummary = ObjectiveJoinGuardSummary()


class ObjectiveJoinRead(BaseModel):
    """`GET /api/agents/{name}/objectives` — target vs actual with freshness.

    Files are truth and they live in the agent's container, so `unavailable`
    is an honest answer rather than a cached number: `agent_stopped`,
    `agent_missing` or `agent_unreachable`, each with `message` naming what to
    do about it.
    """

    agent_name: str
    generated_at: str
    stale_rule: str
    role: Optional[ObjectiveRoleRead] = None
    canon_root: Optional[str] = None
    unavailable: Optional[str] = None
    source: ObjectiveJoinSource
    objectives: List[ObjectiveRead] = []
    findings: List[ObjectiveFinding] = []
    summary: ObjectiveJoinSummary
    message: Optional[str] = None


# ---------------------------------------------------------------------------
# trinity-enterprise#530 — skill sets
# ---------------------------------------------------------------------------

class SkillSetMember(BaseModel):
    name: str
    present: bool
    version: Optional[str] = None
    # The source that wins this member when it is NOT the set's own source.
    shadowed_source: Optional[str] = None
    # trinity-enterprise#736: the library is retiring this member (ent#672).
    deprecated: bool = False


class SkillSetInfo(BaseModel):
    """A set declared by a library source's catalog.yaml. `problems` are codes only."""
    name: str
    source_id: str
    source_name: Optional[str] = None
    shadowed_by: List[Dict[str, Any]] = []
    members: List[SkillSetMember] = []
    status: str  # ok | partial | invalid — only ok is assignable or resolves
    problems: List[str] = []
    requires: Dict[str, List[str]] = {}
    schedules: List[Dict[str, str]] = []  # suggestions only — never created


class AgentSkillSetMember(BaseModel):
    name: str
    state: str  # assigned | conflict | not_assigned | missing_upstream
    version: Optional[str] = None
    shadowed_source: Optional[str] = None
    # trinity-enterprise#736: `deprecation` is the ent#672 code
    # (`deprecated` | `deprecated:<successor>`) an assign note names; None when live.
    deprecated: bool = False
    deprecation: Optional[str] = None


class AgentSkillSetStatus(BaseModel):
    """An assigned set's honest status on one agent (#342)."""
    name: str
    status: str  # ok | partial | unresolved
    # Why a set is unresolved: not_found | invalid | partial_upstream | source_changed.
    # While any held set is unresolved, no set-derived skill is removed (fail-closed).
    reason: Optional[str] = None
    source_id: Optional[str] = None
    drift: bool = False
    members: List[AgentSkillSetMember] = []
    prerequisites: Dict[str, Any] = {}
    suggested_schedules: List[Dict[str, str]] = []
    assigned_by: Optional[str] = None
    assigned_by_agent: Optional[str] = None
    assigned_at: Optional[str] = None


# ---------------------------------------------------------------------------
# trinity-enterprise#631 — tagging a person in a conversation
# ---------------------------------------------------------------------------
# What the TAGGED person reads (their Inbox) and what the TAGGER sees of it.
# Deliberately narrow: no cost, no execution id, no addressee and no ledger
# internals (#78 — internal-only facts never cross to a workspace reader). The
# conversation's id and its content are present ONLY when the reader may see
# the conversation already; a tag grants no access.

class PersonMentionConversation(BaseModel):
    kind: str                      # 'room' | 'chat'
    # Only when the reader can see the conversation — a non-member is told
    # which conversation by name, never handed an id to probe with.
    id: Optional[str] = None
    label: str


class PersonMention(BaseModel):
    """One Inbox item: a person tagged you. Kind *Unread* — never *Action*."""
    id: str
    agent_name: str
    state: str                     # 'unread' | 'read'
    created_at: str
    read_at: Optional[str] = None
    tagged_by: str                 # the tagger's display name
    conversation: PersonMentionConversation


class PersonMentionMessage(BaseModel):
    id: str
    seq: Optional[int] = None
    sender_kind: str               # 'agent' | 'person' | 'system'
    sender_label: str
    content: str
    created_at: Optional[str] = None
    tagged: bool = False           # the message the tag points at


class PersonMentionDetail(PersonMention):
    """The item opened: the tagged message with a little around it — only when
    the reader may already see the conversation; otherwise `can_see` is False,
    there is no content at all, and `can_let_you_in` names who can."""
    can_see: bool
    message: Optional[PersonMentionMessage] = None
    context: List[PersonMentionMessage] = []
    can_let_you_in: List[str] = []


class TaggablePerson(BaseModel):
    """A picker row: enough to tell two colleagues apart, nothing more."""
    email: str
    label: str


class PersonTagState(BaseModel):
    """What the tagger sees on their own message: it landed, and whether it was read."""
    label: str
    state: str                     # 'delivered' | 'read'
    read_at: Optional[str] = None


# --- AAuth person token (trinity-enterprise#878) -----------------------------

class PersonTokenRequest(BaseModel):
    """Body for `POST /api/agents/{name}/aauth/person-token` (ent#878).

    `resource` is an https server identifier (host only). `pending_handle`
    resumes an earlier `pending` answer instead of starting a new request.
    `wait` is the `Prefer: wait=N` the person server is asked to honour,
    clamped so the route stays under the MCP gateway ceiling.
    """
    model_config = ConfigDict(extra="forbid")

    resource: str = Field(..., min_length=9, max_length=2048,
                          description="The resource the person token is for: https://<host>.")
    pending_handle: Optional[str] = Field(
        None, pattern=r"^[A-Za-z0-9_-]{32}$",
        description="Resume a pending interaction returned by an earlier call.",
    )
    wait: Optional[int] = Field(None, ge=0, le=15, description="Prefer: wait=N seconds (default 5 / 15 on resume).")
    execution_id: Optional[str] = Field(None, max_length=200, description="The calling execution, for the audit row.")
    trigger_source: Optional[Literal["mcp", "api", "script"]] = Field(
        None, description="Where the request came from, for the audit row (default api).")


class PersonTokenInteraction(BaseModel):
    """What the agent relays to its owner — nothing here is a secret."""
    url: Optional[str] = None
    code: Optional[str] = None
    link: Optional[str] = None          # `{url}?code={code}`
    pending_handle: str
    retry_after: int
    status: str                         # pending | interacting | slow_down
    expires_at: int


class PersonTokenResponse(BaseModel):
    """Allowlisted person-token outcome (ent#878).

    Deliberately has NO field that can carry the token: it stays in backend
    memory, keyed by `jti`; `tests/unit/test_ent878_aauth_person_token.py`
    pins the field set.
    """
    success: bool = True
    outcome: Literal["issued", "pending", "refused"]
    jti: Optional[str] = None
    aud: Optional[str] = None
    sub: Optional[str] = None
    issuer: Optional[str] = None
    exp: Optional[int] = None
    cached: Optional[bool] = None
    reissued_for_key: Optional[bool] = None
    interaction: Optional[PersonTokenInteraction] = None
    reason: Optional[str] = None
    message: Optional[str] = None
    ps_status: Optional[int] = None
    next_step: str


# --- AAuth resource call (trinity-enterprise#879) -----------------------------

_AAUTH_HANDLE_RE = r"^[A-Za-z0-9_-]{32}$"
#: pchar without `%` (so `@path` is signed byte-for-byte as sent), no query / fragment;
#: `..`, `//`, `.well-known` and the resource's declared control endpoints are refused
#: by the ladder (`resource_client.path_ok`), not repaired here.
_AAUTH_PATH_RE = r"^/[A-Za-z0-9._~!$&'()*+,;=:@/-]*$"


class AAuthResourceCallNew(BaseModel):
    """A NEW resource call (ent#879): `{resource}{path}` as the agent.

    No field can carry a token: the platform holds every token (agent, person,
    auth, resource) and only ever reports `token_kind`. `dedup_label` is
    REQUIRED, as for `call_a2a_agent` — the effect identity is
    `{resource, method, path}` + the label (never the body, #1084).
    """
    model_config = ConfigDict(extra="forbid")

    resource: str = Field(..., min_length=9, max_length=2048,
                          description="The AAuth resource: https://<host> (host only; must be allow-listed).")
    method: Literal["GET", "POST"] = Field("POST", description="GET or POST.")
    path: str = Field(..., min_length=1, max_length=512, pattern=_AAUTH_PATH_RE,
                      description="Absolute, unencoded resource path, e.g. /v1/search_entities.")
    body: Optional[Dict[str, Any]] = Field(
        None, description="JSON object sent as the POST body (ignored for GET); serialised once and signed as sent.")
    justification: Optional[str] = Field(
        None, max_length=500, description="Why the agent needs this, shown to the person at the person server.")
    dedup_label: str = Field(..., min_length=1, max_length=200,
                             description="Names this call within the execution (effect dedup, #1084).")
    execution_id: Optional[str] = Field(None, max_length=200, description="The calling execution (audit + effect guard).")
    trigger_source: Optional[Literal["mcp", "api", "script"]] = Field(
        None, description="Where the request came from, for the audit row (default api).")

    @field_validator("body")
    @classmethod
    def _bounded_body(cls, v):
        if v is not None and len(json.dumps(v, separators=(",", ":"))) > 64 * 1024:
            raise ValueError("body must serialise to at most 64 KiB")
        return v


class AAuthResourceCallResume(BaseModel):
    """Resume a pending resource call by its handle (ent#879).

    Deliberately carries NO call fields: what runs on resume is the stored
    request the person consented to, never caller-supplied arguments.
    """
    model_config = ConfigDict(extra="forbid")

    pending_handle: str = Field(..., pattern=_AAUTH_HANDLE_RE,
                                description="The `interaction.pending_handle` from an earlier answer.")
    wait: Optional[int] = Field(None, ge=0, le=15, description="Prefer: wait=N at the person server (default 15).")
    execution_id: Optional[str] = Field(None, max_length=200)
    trigger_source: Optional[Literal["mcp", "api", "script"]] = None


def _aauth_resource_call_mode(value: Any) -> str:
    """Discriminator: a `pending_handle` means resume; anything else is a new call."""
    if isinstance(value, dict):
        return "resume" if "pending_handle" in value else "call"
    return "resume" if getattr(value, "pending_handle", None) is not None else "call"


#: Body for `POST /api/agents/{name}/aauth/resource-call`: call XOR resume (plan S3).
#: A body mixing the two shapes fails validation on whichever side it lands.
AAuthResourceCallRequest = Annotated[
    Union[Annotated[AAuthResourceCallNew, Tag("call")], Annotated[AAuthResourceCallResume, Tag("resume")]],
    Discriminator(_aauth_resource_call_mode),
]


class AAuthBudget(BaseModel):
    """`AAuth-Budget` as the resource reported it (opportunistic, tolerant)."""
    cost: Optional[int] = None
    balance: Optional[int] = None
    unit: Optional[str] = None


class AAuthResourceInteraction(BaseModel):
    """What the agent relays or waits on — nothing here is a secret."""
    pending_handle: str
    retry_after: int
    requirement: Literal["interaction", "approval", "deferred"]
    at: Literal["person_server", "resource"]
    url: Optional[str] = None
    code: Optional[str] = None
    link: Optional[str] = None          # `{url}?code={code}`
    expires_at: Optional[int] = None


class AAuthResourceCallResponse(BaseModel):
    """Allow-listed resource-call outcome (ent#879), discriminated by `outcome`.

    Deliberately has NO field that can carry a token: `token_kind` is one of
    three words; the body is the resource's answer, sanitised and with every
    token this call held scrubbed. `tests/unit/test_ent879_aauth_resource_route.py`
    pins the field set.
    """
    success: bool = True
    outcome: Literal["result", "interaction_required", "pending", "denied", "expired", "refusal"]
    resource: Optional[str] = None
    method: Optional[str] = None
    path: Optional[str] = None
    status: Optional[int] = None                 # the resource's HTTP status on `result`
    body: Optional[str] = None                   # sanitised text, capped; `truncated` says if cut
    content_type: Optional[str] = None
    truncated: Optional[bool] = None
    budget: Optional[AAuthBudget] = None
    token_kind: Optional[Literal["agent", "person", "auth"]] = None
    challenges: List[str] = Field(default_factory=list)   # the requirement values seen, in order
    replayed: bool = False                       # answered from the effect-guard snapshot
    interaction: Optional[AAuthResourceInteraction] = None
    reason: Optional[str] = None                 # denied / expired reason
    detail: Optional[str] = None
    do_not_retry: Optional[bool] = None
    next_step: str


# ---------------------------------------------------------------------------
# Nevermined card delegation (trinity-enterprise#966). Nevermined holds the
# card and the mandate; these models carry the organization config and never
# echo a secret back.
# ---------------------------------------------------------------------------

def _nevermined_secret(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    if value.splitlines() not in ([], [value]):  # the agent .env splitter's boundary set
        raise ValueError("a Nevermined secret cannot contain a newline")
    value = value.strip()
    return value or None


class NeverminedOrganizationUpdate(BaseModel):
    """PUT /api/nevermined/organization. Secrets are write-only: an absent one
    keeps the stored value."""
    org_id: str = Field(..., min_length=1, max_length=256)
    environment: Literal["sandbox", "live"] = "sandbox"
    widget_secret: Optional[str] = Field(default=None, max_length=4096)
    agent_api_key: Optional[str] = Field(default=None, max_length=4096)

    @field_validator("org_id")
    @classmethod
    def _org_id(cls, v: str) -> str:
        v = v.strip()
        if not v or any(c in v for c in "\r\n"):
            raise ValueError("org_id must be a non-empty single line")
        return v

    @field_validator("widget_secret", "agent_api_key")
    @classmethod
    def _secret(cls, v: Optional[str]) -> Optional[str]:
        return _nevermined_secret(v)


class NeverminedOrganizationState(BaseModel):
    """The organization as any route returns it — no secret field exists here."""
    configured: bool
    org_id: Optional[str] = None
    environment: Optional[Literal["sandbox", "live"]] = None
    updated_at: Optional[str] = None
    updated_by: Optional[str] = None
    active_delegations: int = 0


NEVERMINED_ID_PATTERN = r"^[A-Za-z0-9_-]{8,128}$"


class NeverminedDelegationBind(BaseModel):
    """POST /api/nevermined/agents/{agent_name}/delegation — the ids the
    Nevermined widget handed the browser. Both spellings are accepted."""
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    delegation_id: str = Field(..., alias="delegationId", pattern=NEVERMINED_ID_PATTERN)
    payment_method_id: Optional[str] = Field(default=None, alias="paymentMethodId", pattern=NEVERMINED_ID_PATTERN)
    provider: Optional[str] = Field(default=None, max_length=64)

    @field_validator("provider")
    @classmethod
    def _provider(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        if any(c in v for c in "\r\n"):
            raise ValueError("provider must be a single line")
        return v or None


# --- Terms of use per instance (trinity-enterprise#1107) --------------------

class TermsCurrent(BaseModel):
    """What the terms screen and the Settings editor read."""
    required: bool          # the gate's switch (on by default)
    version: str            # the version a person accepts
    title: str
    text: str               # markdown — the shipped default until replaced
    is_default: bool        # the shipped text is in force
    accepted: bool          # the caller has an acceptance row for `version`


class TermsAccept(BaseModel):
    version: str = Field(..., max_length=100)


class TermsAccepted(BaseModel):
    accepted: bool
    created: bool           # False when this person had already accepted this version
    version: str
    accepted_at: str
    # trinity-enterprise#1170: a same-origin path an inline acceptance hook
    # named for the person to land on, or None (the SPA's own landing rule).
    landing: Optional[str] = None


class TermsUpdate(BaseModel):
    """`PUT /api/terms` — any subset; a text or title save stamps a new version.
    Validated at the boundary AND at the sink (`terms_service.validate_*`),
    because the generic `PUT /api/settings/{key}` is refused for these keys."""
    title: Optional[str] = None
    text: Optional[str] = None
    required: Optional[bool] = None


class TermsAcceptance(BaseModel):
    id: int
    user_id: Optional[int] = None   # None: a Workspace portal session (ruling A(1))
    email: Optional[str] = None
    terms_version: str
    accepted_at: str
    door: Optional[str] = None
    actor_ip: Optional[str] = None


class AgentShareResult(AgentShare):
    """A new share, and whether its invitation went out (trinity-enterprise#459)."""
    # sent | not_needed | invalid_address | unavailable | rate_limited | failed
    invitation: str = "not_needed"


class AccessCandidate(BaseModel):
    """A registered account the Access tab's add field can suggest (trinity-enterprise#450).

    Only what the row shows. `role` is set for an admin reader and absent for
    everyone else, so the list can't be used to find the admins."""
    email: str
    label: str
    role: Optional[str] = None


class AgentInviteResult(BaseModel):
    email: str
    sent: bool = True


# =============================================================================
# Add-on surface (ADDON-001)
#
# An add-on is a companion service an operator installs beside Trinity. It is
# registered by a JSON manifest in TRINITY_ADDONS_DIR (read by
# services/addon_service.py) and shown under Settings › Add-ons and, when it
# declares `nav`, on /addons/<id>. The add-on supplies DATA — canvas blocks and
# a settings schema — and Trinity draws it; no add-on code reaches the browser.
# Every model here forbids unknown keys: a manifest is a contract, and a key we
# do not understand is refused rather than silently ignored.
# =============================================================================

ADDON_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")
# Panel / action ids share the canvas block-id shape.
ADDON_ITEM_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
# A declared upstream path: absolute, a conservative charset, no query.
# `..` and `//` are refused separately (a regex alone reads poorly for both).
ADDON_PATH_RE = re.compile(r"^/[A-Za-z0-9._~/-]{0,200}$")
# A single DNS label — a Docker service name. No dots means no public FQDN and
# no dotted IP literal; the all-digit and 0x forms are refused in the validator.
ADDON_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
ADDON_TOKEN_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
# Trinity's own compose services. An add-on manifest may not point the proxy at
# the platform itself (the backend, Redis, Postgres, ...), whatever the port.
ADDON_RESERVED_HOSTS = frozenset({
    "localhost", "backend", "frontend", "redis", "postgres", "scheduler",
    "mcp-server", "vector", "otel-collector", "cloudflared", "gitea",
    "logs-init", "archives-init",
})
# Trinity's containers are also resolvable by container name (trinity-backend,
# trinity-mcp-server, ...), so every name with this prefix is refused as well.
ADDON_RESERVED_HOST_PREFIX = "trinity-"
ADDON_ICONS = ("puzzle", "shield", "gauge", "lock", "chart", "server")
# The canvas kinds an add-on panel may use. `html` (markup) and `image` (a
# third-party fetch from the viewer's browser) are deliberately absent.
ADDON_BLOCK_KINDS = ("table", "kpi", "markdown", "timeline", "json", "chart", "diagram")
ADDON_PANEL_MAX_BLOCKS = 30
ADDON_PANEL_MAX_BYTES = 256 * 1024
ADDON_SETTINGS_MAX_PROPERTIES = 50
ADDON_SCHEMA_PROPERTY_TYPES = ("string", "boolean", "integer", "number")


def _addon_path(value: str) -> str:
    if not ADDON_PATH_RE.match(value) or ".." in value or "//" in value:
        raise ValueError(
            "path must start with '/', use only letters, digits and . _ ~ / -, "
            "and contain no '..' or '//'"
        )
    return value


class AddonNav(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str = Field(..., min_length=1, max_length=24)


class AddonPanelDecl(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(..., pattern=ADDON_ITEM_ID_RE.pattern)
    title: str = Field(..., min_length=1, max_length=60)
    path: str
    # How often the page re-reads this panel while it is open. 0 = on demand.
    refresh_seconds: int = Field(0, ge=0, le=3600)

    @field_validator("path")
    @classmethod
    def _path(cls, v: str) -> str:
        return _addon_path(v)


class AddonSchemaProperty(BaseModel):
    """One settings field — the supported JSON-Schema subset, nothing more."""
    model_config = ConfigDict(extra="forbid")
    type: Literal["string", "boolean", "integer", "number"]
    title: Optional[str] = Field(None, max_length=60)
    description: Optional[str] = Field(None, max_length=300)
    enum: Optional[List[str]] = Field(None, min_length=1, max_length=50)
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    maxLength: Optional[int] = Field(None, ge=1, le=1000)
    default: Optional[Union[StrictBool, StrictInt, float, str]] = None
    readOnly: bool = False

    @field_validator("enum")
    @classmethod
    def _enum_items(cls, v):
        if v is not None and any(len(x) > 100 for x in v):
            raise ValueError("enum values are at most 100 characters")
        return v

    @model_validator(mode="after")
    def _consistent(self):
        if self.enum is not None and self.type != "string":
            raise ValueError("enum is supported on string properties only")
        if (self.minimum is not None or self.maximum is not None) and self.type not in ("integer", "number"):
            raise ValueError("minimum/maximum apply to integer and number properties only")
        if self.maxLength is not None and self.type != "string":
            raise ValueError("maxLength applies to string properties only")
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("minimum is greater than maximum")
        return self


class AddonSettingsSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["object"]
    properties: Dict[str, AddonSchemaProperty] = Field(..., min_length=1)
    required: List[str] = Field(default_factory=list)

    @field_validator("properties")
    @classmethod
    def _names(cls, v):
        if len(v) > ADDON_SETTINGS_MAX_PROPERTIES:
            raise ValueError(f"at most {ADDON_SETTINGS_MAX_PROPERTIES} properties")
        for name in v:
            if not ADDON_ITEM_ID_RE.match(name):
                raise ValueError(f"property name {name!r} must match {ADDON_ITEM_ID_RE.pattern}")
        return v

    @model_validator(mode="after")
    def _required_known(self):
        unknown = [r for r in self.required if r not in self.properties]
        if unknown:
            raise ValueError(f"required names unknown properties: {unknown}")
        return self


class AddonSettingsDecl(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    schema_: AddonSettingsSchema = Field(..., alias="schema")

    @field_validator("path")
    @classmethod
    def _path(cls, v: str) -> str:
        return _addon_path(v)


class AddonActionDecl(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(..., pattern=ADDON_ITEM_ID_RE.pattern)
    label: str = Field(..., min_length=1, max_length=40)
    description: Optional[str] = Field(None, max_length=300)
    path: str
    danger: bool = False
    # Required when `danger`: the exact text the admin must type to run it.
    confirm_text: Optional[str] = Field(None, min_length=1, max_length=40)

    @field_validator("path")
    @classmethod
    def _path(cls, v: str) -> str:
        return _addon_path(v)

    @model_validator(mode="after")
    def _danger_needs_confirm(self):
        if self.danger and not self.confirm_text:
            raise ValueError("a danger action must declare confirm_text")
        return self


# --- ADDON-002: manifest v2 -------------------------------------------------
# Catalogues are append-only (docs/memory/feature-flows/addon-framework.md).
# Which entries are wired, and which sites are security sites, is service
# knowledge: services/addon_catalogue.py.
ADDON_EVENT_TYPES = ("audit.recorded", "agent.started", "execution.finished", "ask.created", "attention.raised")
ADDON_HOOK_SITES = ("agent.start", "channel.outbound", "execution.dispatch", "credentials.inject")
ADDON_PLATFORM_CONTROLS = ("emergency_stop",)
ADDON_MANIFEST_VERSIONS = (1, 2)
ADDON_V2_FIELDS = ("trinity_version", "health", "events", "policy_hooks", "agent_tools",
                   "agent_panels", "reports", "platform")
ADDON_CAPABILITY_FIELDS = ("events", "policy_hooks", "agent_tools", "reports", "platform")
ADDON_TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,47}$")
_ADDON_VERSION_RANGE_RE = re.compile(r"^(?:(?:>=|<=|==|>|<)\d+\.\d+\.\d+)(?: (?:>=|<=|==|>|<)\d+\.\d+\.\d+){0,3}$")


class AddonHealthDecl(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    interval_seconds: int = Field(60, ge=15, le=3600)

    @field_validator("path")
    @classmethod
    def _path(cls, v: str) -> str:
        return _addon_path(v)


class AddonEventsDecl(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    types: List[str] = Field(..., min_length=1, max_length=20)

    @field_validator("path")
    @classmethod
    def _path(cls, v: str) -> str:
        return _addon_path(v)

    @field_validator("types")
    @classmethod
    def _types(cls, v: List[str]) -> List[str]:
        unknown = [t for t in v if t not in ADDON_EVENT_TYPES]
        if unknown:
            raise ValueError(f"unknown event type(s) {unknown}; known: {list(ADDON_EVENT_TYPES)}")
        if len(set(v)) != len(v):
            raise ValueError("duplicate event types")
        return v


class AddonPolicyHookDecl(BaseModel):
    model_config = ConfigDict(extra="forbid")
    site: str
    path: str
    timeout_ms: int = Field(1500, ge=100, le=3000)
    failure_mode: Literal["fail_closed", "fail_open"] = "fail_closed"

    @field_validator("site")
    @classmethod
    def _site(cls, v: str) -> str:
        if v not in ADDON_HOOK_SITES:
            raise ValueError(f"unknown hook site {v!r}; known: {list(ADDON_HOOK_SITES)}")
        return v

    @field_validator("path")
    @classmethod
    def _path(cls, v: str) -> str:
        return _addon_path(v)


class AddonToolDecl(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(..., pattern=ADDON_TOOL_NAME_RE.pattern)
    description: str = Field(..., min_length=1, max_length=500)
    path: str
    input_schema: AddonSettingsSchema

    @field_validator("path")
    @classmethod
    def _path(cls, v: str) -> str:
        return _addon_path(v)


class AddonReportsDecl(BaseModel):
    model_config = ConfigDict(extra="forbid")
    publish: bool = False


class AddonManifest(BaseModel):
    """The manifest file an installed add-on drops into TRINITY_ADDONS_DIR.

    Version 1 is ADDON-001 (UI only). Version 2 (ADDON-002) adds the declared
    capabilities below; a v1 manifest carrying one of them is refused.
    """
    model_config = ConfigDict(extra="forbid")
    manifest_version: int
    id: str = Field(..., pattern=ADDON_ID_RE.pattern)
    name: str = Field(..., min_length=1, max_length=40)
    version: str = Field(..., min_length=1, max_length=32, pattern=r"^[A-Za-z0-9.+_-]+$")
    description: str = Field("", max_length=300)
    icon: Literal["puzzle", "shield", "gauge", "lock", "chart", "server"] = "puzzle"
    base_url: str = Field(..., max_length=200)
    token_file: Optional[str] = Field(None, pattern=ADDON_TOKEN_FILE_RE.pattern)
    nav: Optional[AddonNav] = None
    panels: List[AddonPanelDecl] = Field(default_factory=list, max_length=20)
    settings: Optional[AddonSettingsDecl] = None
    actions: List[AddonActionDecl] = Field(default_factory=list, max_length=20)
    # ADDON-002 (manifest_version 2 only)
    trinity_version: Optional[str] = Field(None, max_length=80)
    health: Optional[AddonHealthDecl] = None
    events: Optional[AddonEventsDecl] = None
    policy_hooks: List[AddonPolicyHookDecl] = Field(default_factory=list, max_length=10)
    agent_tools: List[AddonToolDecl] = Field(default_factory=list, max_length=20)
    agent_panels: List[AddonPanelDecl] = Field(default_factory=list, max_length=10)
    reports: Optional[AddonReportsDecl] = None
    platform: List[Literal["emergency_stop"]] = Field(default_factory=list, max_length=1)

    @field_validator("manifest_version", mode="before")
    @classmethod
    def _manifest_version(cls, v):
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError("manifest_version must be 1 or 2")
        if v > max(ADDON_MANIFEST_VERSIONS):
            raise ValueError(f"manifest_version {v} is newer than this Trinity understands (1, 2)")
        if v not in ADDON_MANIFEST_VERSIONS:
            raise ValueError("manifest_version must be 1 or 2")
        return v

    @field_validator("trinity_version")
    @classmethod
    def _trinity_version(cls, v):
        if v is not None and not _ADDON_VERSION_RANGE_RE.match(v.strip()):
            raise ValueError(
                "trinity_version must be space-separated comparators (>= > <= < ==) over "
                "MAJOR.MINOR.PATCH, e.g. '>=1.0.0 <2.0.0'"
            )
        return v.strip() if v is not None else v

    @field_validator("base_url")
    @classmethod
    def _base_url(cls, v: str) -> str:
        from urllib.parse import urlsplit
        try:
            parts = urlsplit(v)
            port = parts.port  # raises on a non-numeric port
        except ValueError as exc:
            raise ValueError(f"base_url is not a valid URL: {exc}")
        if parts.scheme != "http":
            raise ValueError("base_url must use http:// (an internal Docker service)")
        if parts.username is not None or parts.password is not None or "@" in parts.netloc:
            raise ValueError("base_url must not carry credentials")
        if parts.path not in ("", "/") or parts.query or parts.fragment:
            raise ValueError("base_url must not carry a path, query or fragment; declare paths per panel")
        host = parts.hostname or ""
        if not ADDON_HOST_RE.match(host):
            raise ValueError(
                "base_url host must be a single-label Docker service name "
                "(lowercase letters, digits and '-', no dots, no IP address)"
            )
        if host.isdigit() or host.startswith("0x"):
            raise ValueError("base_url host must be a service name, not a number")
        if host in ADDON_RESERVED_HOSTS or host.startswith(ADDON_RESERVED_HOST_PREFIX):
            raise ValueError(f"base_url host {host!r} is one of Trinity's own services")
        if port is not None and not (1 <= port <= 65535):
            raise ValueError("base_url port is out of range")
        return f"http://{host}" + (f":{port}" if port else "")

    @model_validator(mode="after")
    def _v2_fields_need_v2(self):
        if self.manifest_version < 2:
            used = [f for f in ADDON_V2_FIELDS if f in self.model_fields_set]
            if used:
                raise ValueError(f"{', '.join(used)}: needs manifest_version 2")
        return self

    @model_validator(mode="after")
    def _unique_ids(self):
        sites = [h.site for h in self.policy_hooks]
        dupes = sorted({s for s in sites if sites.count(s) > 1})
        if dupes:
            raise ValueError(f"duplicate policy hook site(s): {dupes}")
        tools = [t.name for t in self.agent_tools]
        dupes = sorted({t for t in tools if tools.count(t) > 1})
        if dupes:
            raise ValueError(f"duplicate agent tool name(s): {dupes}")
        for label, items in (("panel", self.panels), ("action", self.actions), ("agent panel", self.agent_panels)):
            ids = [i.id for i in items]
            dupes = sorted({i for i in ids if ids.count(i) > 1})
            if dupes:
                raise ValueError(f"duplicate {label} id(s): {dupes}")
        return self


class AddonManifestError(BaseModel):
    file: str
    error: str


class AddonPanelSummary(BaseModel):
    id: str
    title: str
    refresh_seconds: int = 0


class AddonActionSummary(BaseModel):
    id: str
    label: str
    description: Optional[str] = None
    danger: bool = False
    confirm_text: Optional[str] = None


class AddonHealthCheck(BaseModel):
    model_config = ConfigDict(extra="ignore")
    name: str = Field(..., min_length=1, max_length=60)
    status: Literal["ok", "degraded", "down"]
    message: Optional[str] = Field(None, max_length=300)


class AddonCompliance(BaseModel):
    model_config = ConfigDict(extra="ignore")
    status: Literal["pass", "fail", "unknown"]
    summary: Optional[str] = Field(None, max_length=300)


class AddonHealth(BaseModel):
    """An add-on's health answer, validated (ADDON-002 §a/§g)."""
    model_config = ConfigDict(extra="ignore")
    status: Literal["ok", "degraded", "down"]
    message: Optional[str] = Field(None, max_length=300)
    checks: List[AddonHealthCheck] = Field(default_factory=list, max_length=20)
    compliance: Optional[AddonCompliance] = None
    checked_at: Optional[str] = None


class AddonHookSummary(BaseModel):
    site: str
    timeout_ms: int
    declared_failure_mode: str
    effective_failure_mode: str
    security: bool
    wired: bool


class AddonEventTypeSummary(BaseModel):
    type: str
    wired: bool


class AddonEventsSummary(BaseModel):
    types: List[AddonEventTypeSummary] = Field(default_factory=list)
    delivered: int = 0
    failed: int = 0
    dropped: int = 0
    last_error: Optional[str] = None


class AddonToolSummary(BaseModel):
    name: str
    description: str


class AddonSummary(BaseModel):
    """What the UI may know about an add-on. No base_url, never the token."""
    id: str
    name: str
    version: str
    description: str = ""
    icon: str = "puzzle"
    nav: Optional[AddonNav] = None
    panels: List[AddonPanelSummary] = Field(default_factory=list)
    has_settings: bool = False
    actions: List[AddonActionSummary] = Field(default_factory=list)
    # ADDON-002
    manifest_version: int = 1
    state: str = "enabled"
    state_reason: Optional[str] = None
    trinity_version: Optional[str] = None
    capabilities: List[str] = Field(default_factory=list)
    scopes: List[str] = Field(default_factory=list)
    policy_hooks: List[AddonHookSummary] = Field(default_factory=list)
    events: Optional[AddonEventsSummary] = None
    agent_tools: List[AddonToolSummary] = Field(default_factory=list)
    agent_panels: List[AddonPanelSummary] = Field(default_factory=list)
    has_health: bool = False
    health: Optional[AddonHealth] = None


class AddonStateWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    hook_failure_modes: Optional[Dict[str, Literal["fail_closed", "fail_open"]]] = Field(None, max_length=10)


class AddonWhoami(BaseModel):
    id: str
    scopes: List[str] = Field(default_factory=list)


class AddonListResponse(BaseModel):
    addons: List[AddonSummary] = Field(default_factory=list)
    errors: List[AddonManifestError] = Field(default_factory=list)


class AddonPanelResponse(BaseModel):
    """A panel as the add-on answered it, after validation."""
    model_config = ConfigDict(extra="ignore")
    blocks: List[CanvasBlock] = Field(default_factory=list, max_length=ADDON_PANEL_MAX_BLOCKS)
    updated_at: Optional[str] = Field(None, max_length=40)
    summary: Optional[str] = Field(None, max_length=300)

    @field_validator("blocks")
    @classmethod
    def _kinds(cls, v):
        bad = sorted({b.kind for b in v if b.kind not in ADDON_BLOCK_KINDS})
        if bad:
            raise ValueError(f"block kind(s) not allowed for add-ons: {bad}")
        for b in v:
            if b.kind == "diagram":
                src = b.payload.get("mermaid") if isinstance(b.payload, dict) else None
                if isinstance(src, str) and len(src) > CANVAS_DIAGRAM_MAX_CHARS:
                    raise ValueError("diagram source is too long")
        return v


class AddonSettingsResponse(BaseModel):
    schema_: AddonSettingsSchema = Field(..., alias="schema", serialization_alias="schema")
    values: Dict[str, Any] = Field(default_factory=dict)
    note: Optional[str] = Field(None, max_length=300)

    model_config = ConfigDict(populate_by_name=True)


class AddonSettingsWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    values: Dict[str, Any] = Field(..., max_length=ADDON_SETTINGS_MAX_PROPERTIES)


class AddonActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: Optional[str] = Field(None, max_length=40)


class AddonActionResult(BaseModel):
    ok: bool
    message: Optional[str] = Field(None, max_length=500)
