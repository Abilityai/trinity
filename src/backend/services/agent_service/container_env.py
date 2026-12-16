"""The one builder of an agent container's environment (#3633).

Four sites hand an env to Docker for an agent container:

    create           crud._build_env_vars                          (the request)
    drift            lifecycle.recreate_container_with_updated_config  (the old container's env)
    rebuild          lifecycle.recreate_missing_container          (DB rows + the volume's template.yaml)
    system           system_agent_service._create_system_agent      (the bundled template)

Each used to assemble it by hand, so a property added to one and not the others
shipped green five times (#1811 TEMPLATE_NAME, #1871 log_config, ent#123 git
env, #2541 restart policy, #3590 pull flag). Here the steps are written once.
A site builds an `AgentEnvContext` (an adapter, no steps) and calls
`build_agent_env`. What differs between sites is a field on the context or a
`site ==` branch inside one contributor, never a second body.

**Contributor contract.** A contributor declares the keys it owns for a context
and returns a verdict for EVERY owned key: a string (set), `CLEAR` (absent) or
`KEEP` (the old container's value, absent when there is none). The builder
rejects a missing verdict, so set-or-clear is enforced by the framework rather
than remembered by the author (#3010, #1081 B1, #2127 were each a forgotten
clear). A contributor may read the output of contributors that ran before it
(`env_so_far`); the order in `_CONTRIBUTORS` is part of the contract.

**Unowned keys** are carried from the old container byte-identical on a drift
recreate (image ENV such as PATH/HOME, keys an operator added, keys no code
writes any more) and are absent everywhere else, because there is no prior.

`tests/unit/test_3633_container_env_parity.py` drives all four sites at runtime
and checks they agree; `tests/unit/test_3633_env_builder_guard.py` keeps every
env write in this module.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from typing import Callable, Dict, FrozenSet, Literal, Mapping, Optional

from database import db
from services.agent_auth import derive_agent_token
from services.settings_service import get_anthropic_api_key, get_opencode_provider_env, OPENCODE_PROVIDER_ENV_KEYS
from .capabilities import AGENT_DEFAULT_TMPDIR
from db.agents import SYSTEM_AGENT_NAME
from .helpers import is_claude_runtime

logger = logging.getLogger(__name__)

Site = Literal["create", "drift", "rebuild", "system"]


class _Verdict:
    def __init__(self, name: str):
        self.name = name

    def __repr__(self) -> str:  # pragma: no cover — debugging aid
        return self.name


CLEAR = _Verdict("CLEAR")
KEEP = _Verdict("KEEP")


class EnvContractError(RuntimeError):
    """A contributor broke the contract. Messages name keys, never values: the
    env carries credentials."""


# ---------------------------------------------------------------------------
# Context
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class GitEnvInputs:
    """The git block's inputs, decided once by the site's adapter.

    ``introduce`` False is the drift path's never-introduce guard (ent#109): the
    container carries no git block and none may be added without a token, so
    every git key is KEEP. ``pat`` None means "nothing to bake": the carried
    value is KEEP (``GITHUB_PAT`` is set-only while a repo is bound).
    ``upstream`` None keeps the carried value: the column is newer than most
    agents (#3633), so an unknown is not a clear.
    """
    repo: Optional[str] = None
    pat: Optional[str] = None
    broker: bool = False
    introduce: bool = True
    source_mode: bool = False
    source_branch: str = "main"
    working_branch: Optional[str] = None
    upstream: Optional[str] = None
    auto_sync: bool = False
    pull_sync: bool = False


@dataclass(frozen=True)
class AgentEnvContext:
    agent_name: str
    site: Site
    runtime: Optional[str] = "claude-code"
    runtime_model: str = ""
    template_name: str = ""
    prior_env: Mapping[str, str] = field(default_factory=dict)
    mcp_key: Optional[str] = None
    mcp_url: Optional[str] = None
    subscription_id: Optional[str] = None
    subscription_token: Optional[str] = None
    use_platform_key: bool = True
    guardrails: Optional[dict] = None
    git: GitEnvInputs = field(default_factory=GitEnvInputs)

    @property
    def is_system(self) -> bool:
        # #1816: a name test, like `helpers.is_system_agent_name`.
        return self.site == "system" or self.agent_name == SYSTEM_AGENT_NAME


Verdicts = Dict[str, object]


@dataclass(frozen=True)
class Contributor:
    name: str
    owns: Callable[[AgentEnvContext], FrozenSet[str]]
    derive: Callable[[AgentEnvContext, Mapping[str, str]], Verdicts]


def _fixed(*keys: str) -> Callable[[AgentEnvContext], FrozenSet[str]]:
    s = frozenset(keys)
    return lambda ctx: s


# ---------------------------------------------------------------------------
# Contributors, in contract order
# ---------------------------------------------------------------------------

_BASE_KEYS = (
    "AGENT_NAME", "CREDENTIALS_FILE", "ENABLE_SSH", "ENABLE_AGENT_UI", "AGENT_SERVER_PORT",
    "TEMPLATE_NAME", "AGENT_RUNTIME", "AGENT_RUNTIME_MODEL", "TMPDIR",
)


def _base(ctx: AgentEnvContext, env: Mapping[str, str]) -> Verdicts:
    out: Verdicts = {
        # #3813: the agent's own identity follows the CURRENT name on every
        # path; a replayed AGENT_NAME left a renamed agent calling in as the
        # dead name.
        "AGENT_NAME": ctx.agent_name,
        # trinity-enterprise#1168: no sshd until a grant starts one on demand.
        # Set, never kept: an old container may carry ENABLE_SSH=true.
        "ENABLE_SSH": "false",
    }
    if ctx.site == "drift":
        # The rest is identity fixed at creation; a recreate replays it.
        out.update({k: KEEP for k in ("CREDENTIALS_FILE", "ENABLE_AGENT_UI", "AGENT_SERVER_PORT",
                                      "TEMPLATE_NAME", "AGENT_RUNTIME", "AGENT_RUNTIME_MODEL")})
        # #1098: a template/user TMPDIR wins; a pre-#1098 container gains the default.
        out["TMPDIR"] = KEEP if ctx.prior_env.get("TMPDIR") else AGENT_DEFAULT_TMPDIR
        return out
    out.update({
        # #1816: the orchestrator carries no credentials file and no runtime keys.
        "CREDENTIALS_FILE": CLEAR if ctx.site == "system" else "/config/credentials.json",
        "ENABLE_AGENT_UI": "true",
        "AGENT_SERVER_PORT": "8000",
        # #1811: startup.sh gates local-template init on it; /info reports it.
        "TEMPLATE_NAME": ctx.template_name or "",
        "AGENT_RUNTIME": CLEAR if ctx.site == "system" else (ctx.runtime or "claude-code"),
        "AGENT_RUNTIME_MODEL": CLEAR if ctx.site == "system" else (ctx.runtime_model or ""),
        # #1098: scratch off the 100 MB noexec /tmp tmpfs.
        "TMPDIR": AGENT_DEFAULT_TMPDIR,
    })
    return out


def _is_opencode(ctx: AgentEnvContext) -> bool:
    return (ctx.runtime or "").strip().lower() == "opencode" and ctx.site != "system"


def _opencode(ctx: AgentEnvContext, env: Mapping[str, str]) -> Verdicts:
    # Abilityai/lilu#653: the platform OpenCode provider tier follows the
    # current settings. Owned only for an opencode agent: any other runtime's
    # env must not grow a second provider's key, nor lose one it carries.
    tier = get_opencode_provider_env()
    return {k: tier.get(k) or CLEAR for k in OPENCODE_PROVIDER_ENV_KEYS}


def _auth(ctx: AgentEnvContext, env: Mapping[str, str]) -> Verdicts:
    """SUB-002, one rule for every site, the one `check_api_key_env_matches`
    checks: a subscription (Claude runtimes only) wins and removes the API key;
    otherwise the platform key follows `use_platform_api_key`, for every
    runtime. Claude Code prefers the API key over the OAuth token, so the two
    are never both present.

    A non-Claude runtime never receives a Claude OAuth token (#1187 decision
    7): every adapter leaves `subscription_id` empty for one.
    """
    if ctx.subscription_id:
        return {
            # A token that no longer decrypts keeps whatever the container has.
            "CLAUDE_CODE_OAUTH_TOKEN": ctx.subscription_token or KEEP,
            "ANTHROPIC_API_KEY": CLEAR,
        }
    return {
        "CLAUDE_CODE_OAUTH_TOKEN": CLEAR,
        "ANTHROPIC_API_KEY": get_anthropic_api_key() if ctx.use_platform_key else CLEAR,
    }


def _is_gemini(ctx: AgentEnvContext) -> bool:
    return ctx.runtime in ("gemini-cli", "gemini") and ctx.site != "system"


def _gemini(ctx: AgentEnvContext, env: Mapping[str, str]) -> Verdicts:
    # ent#582: the saved Settings key first, then GEMINI_API_KEY/GOOGLE_API_KEY
    # env. Lazy: creation harnesses stub `services.*` selectively at load.
    from services.settings_service import get_gemini_api_key

    key = get_gemini_api_key()
    if not key:
        logger.warning(
            "Gemini runtime selected but no Gemini key configured "
            "(Settings or GEMINI_API_KEY/GOOGLE_API_KEY)"
        )
    return {"GEMINI_API_KEY": key or KEEP}


_OTEL_KEYS = (
    "CLAUDE_CODE_ENABLE_TELEMETRY", "OTEL_METRICS_EXPORTER", "OTEL_LOGS_EXPORTER",
    "OTEL_EXPORTER_OTLP_PROTOCOL", "OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_METRIC_EXPORT_INTERVAL",
    "OTEL_SDK_DISABLED",
)


def _otel(ctx: AgentEnvContext, env: Mapping[str, str]) -> Verdicts:
    if ctx.site == "drift":
        out: Verdicts = {k: KEEP for k in _OTEL_KEYS}
        # #3106: a container created before OTEL_SDK_DISABLED existed gains it
        # where Claude Code's OTEL env is present; a value set on purpose stays.
        if "OTEL_EXPORTER_OTLP_PROTOCOL" in ctx.prior_env and "OTEL_SDK_DISABLED" not in ctx.prior_env:
            out["OTEL_SDK_DISABLED"] = "true"
        return out
    if os.getenv("OTEL_ENABLED", "1") != "1":
        return {k: CLEAR for k in _OTEL_KEYS}
    return {
        "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
        "OTEL_METRICS_EXPORTER": os.getenv("OTEL_METRICS_EXPORTER", "otlp"),
        "OTEL_LOGS_EXPORTER": os.getenv("OTEL_LOGS_EXPORTER", "otlp"),
        "OTEL_EXPORTER_OTLP_PROTOCOL": os.getenv("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc"),
        "OTEL_EXPORTER_OTLP_ENDPOINT": os.getenv("OTEL_COLLECTOR_ENDPOINT", "http://trinity-otel-collector:4317"),
        "OTEL_METRIC_EXPORT_INTERVAL": os.getenv("OTEL_METRIC_EXPORT_INTERVAL", "60000"),
        # #3106: FastAPI >= 0.142 reads the same OTEL_* names, refuses grpc and
        # the agent server exits on boot. Claude Code does not read this flag.
        "OTEL_SDK_DISABLED": "true",
    }


def _run_limits(ctx: AgentEnvContext, env: Mapping[str, str]) -> Verdicts:
    # #1369 stall-watchdog ceiling, #2127 early-finalize idle ceiling: the
    # CURRENT backend env on every path, so changing or unsetting one takes
    # effect on the next recreate. Unset leaves the agent-side default.
    out: Verdicts = {}
    for key in ("AGENT_TOOL_STALL_LIMIT_S", "AGENT_IDLE_FINALIZE_S"):
        val = (os.getenv(key) or "").strip()
        out[key] = val or CLEAR
    return out


def _guardrails(ctx: AgentEnvContext, env: Mapping[str, str]) -> Verdicts:
    # GUARD-001: per-agent overrides; the baseline always applies in-container.
    return {"AGENT_GUARDRAILS": json.dumps(ctx.guardrails) if ctx.guardrails else CLEAR}


def _mcp_owns(ctx: AgentEnvContext) -> FrozenSet[str]:
    # The system agent's TRINITY_BACKEND_URL belongs to the pull contributor
    # (#1816: it is the heartbeat gate; #3814: a piloted orchestrator needs it).
    if ctx.is_system:
        return frozenset({"TRINITY_MCP_URL", "TRINITY_MCP_API_KEY"})
    return frozenset({"TRINITY_MCP_URL", "TRINITY_MCP_API_KEY", "TRINITY_BACKEND_URL"})


def _backend_url() -> str:
    return os.getenv("TRINITY_BACKEND_URL", "http://backend:8000")


def _mcp(ctx: AgentEnvContext, env: Mapping[str, str]) -> Verdicts:
    if ctx.site == "drift":
        # #1854: the key's plaintext exists only in the old container (only its
        # hash is stored); a rotation or self-heal passes a new one as an
        # override, applied after every contributor.
        out: Verdicts = {"TRINITY_MCP_URL": KEEP, "TRINITY_MCP_API_KEY": KEEP}
        if not ctx.is_system:
            # #1081 G2 / #307 / #1083: a legacy container that predates the
            # callback URL gains it; a baked value is kept.
            out["TRINITY_BACKEND_URL"] = KEEP if ctx.prior_env.get("TRINITY_BACKEND_URL") else _backend_url()
        return out
    if not ctx.mcp_key:
        return {k: CLEAR for k in _mcp_owns(ctx)}
    out = {
        "TRINITY_MCP_URL": ctx.mcp_url or os.getenv("TRINITY_MCP_URL", "http://mcp-server:8080/mcp"),
        "TRINITY_MCP_API_KEY": ctx.mcp_key,
    }
    if not ctx.is_system:
        # RELIABILITY-004 / #307: the heartbeat, authenticated by the key above.
        out["TRINITY_BACKEND_URL"] = _backend_url()
    return out


def _agent_token(ctx: AgentEnvContext, env: Mapping[str, str]) -> Verdicts:
    # #1159: derived from the stable master under the CURRENT name; raises when
    # AGENT_AUTH_SECRET is unset (fail-closed, never tokenless).
    return {"TRINITY_AGENT_AUTH_TOKEN": derive_agent_token(ctx.agent_name)}


_GIT_KEYS = (
    "GITHUB_REPO", "GITHUB_PAT", "GH_TOKEN", "GITHUB_TOKEN", "GIT_SYNC_ENABLED",
    "GIT_SOURCE_MODE", "GIT_SOURCE_BRANCH", "GIT_WORKING_BRANCH", "GIT_UPSTREAM_REPO",
    "GIT_SYNC_AUTO", "GIT_SYNC_PULL", "TRINITY_GIT_BASE_URL", "TRINITY_GIT_TOKEN_BROKER",
)


def _git_owns(ctx: AgentEnvContext) -> FrozenSet[str]:
    return frozenset() if ctx.site == "system" else frozenset(_GIT_KEYS)


def _git(ctx: AgentEnvContext, env: Mapping[str, str]) -> Verdicts:
    """The GitHub-sync block (#1574/#93/#389/ent#109/ent#123/ent#1278)."""
    from services.github_token_provider import BROKER_ENV

    g = ctx.git
    if not g.repo:
        # No binding: nothing of the block may survive (a deleted row, an
        # aborted create).
        return {k: CLEAR for k in _GIT_KEYS}

    out: Verdicts
    if not g.introduce:
        # ent#109: correct, never introduce. KEEP the whole carried block; the
        # broker flag is re-derived, never carried.
        out = {k: KEEP for k in _GIT_KEYS}
        out[BROKER_ENV] = CLEAR
        pat = ctx.prior_env.get("GITHUB_PAT")
    else:
        out = {"GITHUB_REPO": g.repo, "GIT_SYNC_ENABLED": "true"}
        if g.broker:
            # trinity-enterprise#1278: no token is baked; the credential helper
            # fetches a short-lived one per git operation.
            out[BROKER_ENV] = "1"
            out["GITHUB_PAT"] = CLEAR
            pat = None
        else:
            out[BROKER_ENV] = CLEAR
            # Set-only while bound: nothing to bake keeps the carried token, so
            # an unrelated recreate never revokes a live agent's push.
            out["GITHUB_PAT"] = g.pat or KEEP
            pat = g.pat or ctx.prior_env.get("GITHUB_PAT")
        if g.source_mode:
            out["GIT_SOURCE_MODE"] = "true"
            out["GIT_SOURCE_BRANCH"] = g.source_branch or "main"
            out["GIT_WORKING_BRANCH"] = CLEAR
        else:
            out["GIT_SOURCE_MODE"] = CLEAR
            out["GIT_SOURCE_BRANCH"] = CLEAR
            out["GIT_WORKING_BRANCH"] = g.working_branch or KEEP
        # trinity-enterprise#93: the credential-less `upstream` remote.
        out["GIT_UPSTREAM_REPO"] = g.upstream or KEEP
        # #3010 / trinity-enterprise#703: the in-container loops read the DB
        # flags live; these are only their fallback when the backend is down.
        out["GIT_SYNC_AUTO"] = "true" if g.auto_sync else CLEAR
        out["GIT_SYNC_PULL"] = "true" if g.pull_sync else CLEAR
        # Dev/self-host base-URL override, from the CURRENT backend env.
        out["TRINITY_GIT_BASE_URL"] = (os.getenv("TRINITY_GIT_BASE_URL") or "").strip() or CLEAR

    # #1574: the same managed token authenticates the gh CLI and the REST API;
    # it always tracks the final GITHUB_PAT and is never set without one.
    out["GH_TOKEN"] = pat or CLEAR
    out["GITHUB_TOKEN"] = pat or CLEAR
    return out


def _pull_owns(ctx: AgentEnvContext) -> FrozenSet[str]:
    from .pull_mode import PULL_MODE_ENV_KEYS

    keys = set(PULL_MODE_ENV_KEYS)
    if ctx.is_system:
        keys.add("TRINITY_BACKEND_URL")
    return frozenset(keys)


def _pull(ctx: AgentEnvContext, env: Mapping[str, str]) -> Verdicts:
    # #946 / #1081 Phase 2 / #3590 / #3814: `apply_pull_mode_env` stays the one
    # owner of the set-or-clear idiom; it runs on a scratch copy of the keys
    # this contributor owns.
    from . import pull_mode

    owned = _pull_owns(ctx)
    scratch = {k: env[k] for k in owned if k in env}
    pull_mode.apply_pull_mode_env(ctx.agent_name, scratch)
    return {k: scratch.get(k) or CLEAR for k in owned}


_CONTRIBUTORS = (
    Contributor("base", _fixed(*_BASE_KEYS), _base),
    Contributor("opencode", lambda c: frozenset(OPENCODE_PROVIDER_ENV_KEYS) if _is_opencode(c) else frozenset(), _opencode),
    Contributor("auth", _fixed("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"), _auth),
    Contributor("gemini", lambda c: frozenset({"GEMINI_API_KEY"}) if _is_gemini(c) else frozenset(), _gemini),
    Contributor("otel", _fixed(*_OTEL_KEYS), _otel),
    Contributor("run_limits", _fixed("AGENT_TOOL_STALL_LIMIT_S", "AGENT_IDLE_FINALIZE_S"), _run_limits),
    Contributor("guardrails", _fixed("AGENT_GUARDRAILS"), _guardrails),
    Contributor("mcp", _mcp_owns, _mcp),
    Contributor("agent_token", _fixed("TRINITY_AGENT_AUTH_TOKEN"), _agent_token),
    Contributor("git", _git_owns, _git),
    Contributor("pull", _pull_owns, _pull),
)

#: Keys an `overrides` mapping may force: #1854 MCP-key rotation / self-heal.
_OVERRIDABLE_PREFIX = "TRINITY_MCP_"


def owned_keys(ctx: AgentEnvContext) -> Dict[str, str]:
    """`{key: contributor}` for this context. Raises when two contributors own
    one key, so a site cannot drift into two writers."""
    seen: Dict[str, str] = {}
    for c in _CONTRIBUTORS:
        for key in c.owns(ctx):
            if key in seen:
                raise EnvContractError(f"{key} owned by both {seen[key]} and {c.name} ({ctx.site})")
            seen[key] = c.name
    return seen


def build_agent_env(ctx: AgentEnvContext, *, overrides: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """The container env for `ctx`. The only place the env steps are written."""
    owned_keys(ctx)
    env: Dict[str, str] = dict(ctx.prior_env) if ctx.site == "drift" else {}
    for c in _CONTRIBUTORS:
        owned = c.owns(ctx)
        if not owned:
            continue
        verdicts = c.derive(ctx, env)
        missing = owned - set(verdicts)
        extra = set(verdicts) - owned
        if missing or extra:
            raise EnvContractError(
                f"contributor {c.name} ({ctx.site}): missing verdicts {sorted(missing)}, "
                f"unowned keys {sorted(extra)}"
            )
        for key, verdict in verdicts.items():
            if verdict is KEEP:
                if key in ctx.prior_env:
                    env[key] = ctx.prior_env[key]
                else:
                    env.pop(key, None)
            elif verdict is CLEAR:
                env.pop(key, None)
            elif isinstance(verdict, str):
                env[key] = verdict
            else:
                raise EnvContractError(f"contributor {c.name}: {key} verdict is not a string")
    if overrides:
        bad = sorted(k for k in overrides if not str(k).startswith(_OVERRIDABLE_PREFIX))
        if bad:
            raise EnvContractError(f"overrides may only force {_OVERRIDABLE_PREFIX}* keys, got {bad}")
        env.update({str(k): str(v) for k, v in overrides.items() if k})
    return env


# ---------------------------------------------------------------------------
# Adapters: each turns one site's source into a context. No env steps here.
# ---------------------------------------------------------------------------

def _row(git_config, key: str):
    if git_config is None:
        return None
    if isinstance(git_config, dict):
        return git_config.get(key)
    return getattr(git_config, key, None)


def git_inputs_from_db(
    agent_name: str,
    prior_env: Mapping[str, str],
    *,
    pat_gate: Literal["effective", "per_agent_only"],
    coverage: Optional[bool] = False,
) -> GitEnvInputs:
    """The git block's inputs from persisted state, for the two recreate paths.

    ``pat_gate`` is never inherited, always stated by the call site; the two
    paths gate the PAT differently on purpose and a shared default would leak a
    credential:

    ``"per_agent_only"`` (drift)
        #211's opt-in guard: resolve the effective PAT only when the container
        already carries one (or a broker flag), or a per-agent PAT row exists.
        A global-only platform PAT is never injected into a previously-tokenless
        container; otherwise `configure_push_remote` (startup.sh) clears the
        push blackhole and a tokenless agent could push a private workspace to a
        shared public upstream (ent#162).

    ``"effective"`` (rebuild)
        Per-agent → global. There is no old container to inherit a token from,
        and the row's own existence is the opt-in.

    **The gate is the REPO, not the PAT** (ent#123): a tokenless agent still
    gets GITHUB_REPO + GIT_SYNC_ENABLED, or startup.sh never clones and the
    rebuild is a silently empty agent with green health (#843/#1439).

    **Correct, never introduce (drift only).** `POST /{agent}/git/initialize`
    writes a row and pushes with the (often global) PAT but bakes no env, and
    its only credential lives in `.git/config`. Introducing GIT_SYNC_ENABLED
    with no GITHUB_PAT is what startup.sh reads as "deliberately tokenless": it
    rewrites origin to the credential-less URL, destroying that token. So on
    drift the block is only corrected when the container already carries a repo
    (or a PAT is allowed). Rebuild is exempt: not introducing it there IS the
    #843/#1439 bug.

    **Broker mode** (ent#1278/ent#1279): decided once, here, from the CARRIED
    env, through `wants_broker`, the function the drift predicate uses.

    Reads DB state; writes none. GIT_SYNC_AUTO / GIT_SYNC_PULL come from the DB
    flags alone (#3010, ent#703): the old `DB OR baked env` never let an
    owner's OFF stick.
    """
    from services.github_token_provider import BROKER_ENV, wants_broker

    git_config = db.get_git_config(agent_name)
    repo = _row(git_config, "github_repo")
    if not repo:
        return GitEnvInputs()

    carried_flag = prior_env.get(BROKER_ENV) == "1"
    own_pat = db.get_agent_github_pat(agent_name)
    if pat_gate == "effective":
        pat_allowed = True
    elif pat_gate == "per_agent_only":
        pat_allowed = bool(prior_env.get("GITHUB_PAT")) or carried_flag or bool(own_pat)
    else:
        raise ValueError(f"unknown pat_gate: {pat_gate!r}")

    broker = False
    if carried_flag or coverage:
        if pat_gate == "effective":
            from routers.git import get_github_pat_for_agent as _effective_pat

            would_bake = bool(_effective_pat(agent_name))
        else:
            would_bake = bool(prior_env.get("GITHUB_PAT"))
        broker = wants_broker(
            coverage=coverage,
            carried_flag=carried_flag,
            would_bake_pat=would_bake,
            has_own_pat=bool(own_pat),
        )

    introduce = not (pat_gate == "per_agent_only" and not (prior_env.get("GITHUB_REPO") or pat_allowed))

    pat = None
    if introduce and not broker and pat_allowed:
        from routers.git import get_github_pat_for_agent

        pat = get_github_pat_for_agent(agent_name) or None

    return GitEnvInputs(
        repo=repo,
        pat=pat,
        broker=broker,
        introduce=introduce,
        source_mode=bool(_row(git_config, "source_mode")),
        source_branch=_row(git_config, "source_branch") or "main",
        working_branch=_row(git_config, "working_branch"),
        upstream=_row(git_config, "upstream_repo"),
        auto_sync=bool(_row(git_config, "auto_sync_enabled")),
        pull_sync=bool(_row(git_config, "pull_sync_enabled")),
    )


def _persisted_auth(agent_name: str, runtime: Optional[str]) -> dict:
    # Subscriptions are Claude-OAuth tokens: a non-Claude agent never gets one,
    # even if a row somehow exists for it (#1187 decision 7).
    sub_id = db.get_agent_subscription_id(agent_name) if is_claude_runtime(runtime) else None
    return {
        "subscription_id": sub_id,
        "subscription_token": db.get_subscription_token(sub_id) if sub_id else None,
        "use_platform_key": bool(db.get_use_platform_api_key(agent_name)),
    }


def context_for_create(
    config,
    *,
    mcp_key: Optional[str],
    mcp_url: str,
    subscription_id: Optional[str],
    subscription_token: Optional[str],
    git: GitEnvInputs,
) -> AgentEnvContext:
    """Creation: the request. A new agent's `use_platform_api_key` is on (the
    column default), so the platform key applies unless a subscription won."""
    guardrails = db.get_guardrails_config(config.name)
    # trinity-enterprise#1512: a new agent has no row yet; its declared run
    # limits are baked here and stored right after, so the first start already
    # runs with them and the drift check agrees.
    if not guardrails and getattr(config, "run_limits", None):
        guardrails = dict(config.run_limits)
    return AgentEnvContext(
        agent_name=config.name,
        site="create",
        runtime=config.runtime or "claude-code",
        runtime_model=config.runtime_model or "",
        template_name=config.template or "",
        mcp_key=mcp_key,
        mcp_url=mcp_url,
        subscription_id=subscription_id if subscription_token else None,
        subscription_token=subscription_token,
        use_platform_key=True,
        guardrails=guardrails or None,
        git=git,
    )


def context_for_drift(
    agent_name: str,
    prior_env: Mapping[str, str],
    *,
    runtime: str,
    coverage: Optional[bool] = False,
) -> AgentEnvContext:
    """Config-drift recreate: the old container's env plus current DB state."""
    return AgentEnvContext(
        agent_name=agent_name,
        site="drift",
        runtime=runtime,
        prior_env=dict(prior_env),
        guardrails=db.get_guardrails_config(agent_name) or None,
        git=git_inputs_from_db(agent_name, prior_env, pat_gate="per_agent_only", coverage=coverage),
        **_persisted_auth(agent_name, runtime),
    )


def context_for_rebuild(
    agent_name: str,
    *,
    runtime: str,
    runtime_model: str,
    template_name: str,
    mcp_key: Optional[str],
    coverage: Optional[bool] = False,
) -> AgentEnvContext:
    """Rebuild from nothing (#1559): DB rows plus the volume's template.yaml."""
    return AgentEnvContext(
        agent_name=agent_name,
        site="rebuild",
        runtime=runtime,
        runtime_model=runtime_model,
        template_name=template_name,
        mcp_key=mcp_key,
        guardrails=db.get_guardrails_config(agent_name) or None,
        git=git_inputs_from_db(agent_name, {}, pat_gate="effective", coverage=coverage),
        **_persisted_auth(agent_name, runtime),
    )


def context_for_system(agent_name: str, *, template_name: str, mcp_key: Optional[str], mcp_url: str) -> AgentEnvContext:
    """The orchestrator (#1816): its own template, a system-scoped key, no
    git binding, no credentials file, no runtime keys."""
    return AgentEnvContext(
        agent_name=agent_name,
        site="system",
        runtime="claude-code",
        template_name=template_name,
        mcp_key=mcp_key,
        mcp_url=mcp_url,
        guardrails=db.get_guardrails_config(agent_name) or None,
        **_persisted_auth(agent_name, "claude-code"),
    )
