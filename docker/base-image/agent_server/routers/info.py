"""
Agent info, template info, health, and metrics endpoints.
"""
import os
import json
import asyncio
import logging
import threading
from pathlib import Path
from typing import Dict, Any, List

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from ..models import AgentInfo
from ..safe_yaml import AliasPolicy, load_hardened_yaml
from ..state import agent_state
from ..runtime_names import OPENCODE_RUNTIMES, is_claude_runtime, normalize_runtime

logger = logging.getLogger(__name__)
router = APIRouter()


def _credential_mcp_server_names(block) -> List[str]:
    """Server names under `credentials.mcp_servers`, tolerant of any shape.

    A DUPLICATE of `services.template_service.credential_mcp_server_names`
    (trinity-enterprise#128), not an import: the agent server ships in its own
    image and structurally cannot import `src/backend`. The two copies must
    agree on every malformed shape, so a BEHAVIOURAL parity test drives one
    shared table through both — see
    `tests/unit/test_ent128b2_credential_setup.py`. (The vendored-byte-identical
    variant of this pattern is `services/credential_paths.py` and
    `services/model_context.py`; a 6-line reader does not earn a whole vendored
    module, but it does earn the same guard, because before ent#128 NO parity
    test covered this file and the copies could diverge freely.)

    Returns `[]` — never raises — for a null, list, string or scalar block at
    either level. `template.yaml` here is read from the agent's own workspace,
    which the agent itself can rewrite, so a crash is reachable without an
    operator ever touching it.
    """
    if not isinstance(block, dict):
        return []
    servers = block.get("mcp_servers")
    if not isinstance(servers, dict):
        return []
    return [str(name) for name in servers]


def _diagnostics() -> Dict[str, Any]:
    """Lightweight runtime gauges for spotting accumulator leaks. #333."""
    try:
        thread_count = threading.active_count()
    except Exception:
        thread_count = -1

    try:
        loop = asyncio.get_running_loop()
        task_count = len(asyncio.all_tasks(loop))
    except RuntimeError:
        task_count = -1

    running_executions = -1
    try:
        from ..services.process_registry import get_process_registry
        running_executions = len(get_process_registry().list_running())
    except Exception:
        pass

    return {
        "thread_count": thread_count,
        "asyncio_task_count": task_count,
        "running_executions": running_executions,
        "conversation_history_size": len(agent_state.conversation_history),
        "conversation_history_limit": agent_state.history_limit,
    }


def _clone_status() -> str:
    """#1439: coarse, server-computed identity-clone status for /health.

    Reads the agent-writable /home/developer/.git-clone-status defensively —
    it is UNTRUSTED input (the workspace runs as the same UID as the agent):
    size-capped, JSON-parsed inside a guard, whitelisted to a fixed enum.
    Absent / malformed / oversized ⇒ "ok" (never flip a healthy agent unhealthy
    on a corrupt or missing marker). Only an explicit, well-formed
    {"status": "failed"} maps to "failed".

    NEVER returns the file's repo/branch/error strings: /health is intentionally
    unauthenticated and reachable by every peer on the agent network (#1159), so
    agent-controlled strings must not reach it (cross-tenant disclosure /
    operator-UI injection). startup.sh writes this marker on a failed GitHub
    clone and clears it on success.
    """
    path = "/home/developer/.git-clone-status"
    try:
        if os.path.getsize(path) > 4096:
            return "ok"
        with open(path, "r") as f:
            data = json.loads(f.read(4096))
    except (OSError, ValueError):
        return "ok"
    if isinstance(data, dict) and data.get("status") == "failed":
        return "failed"
    return "ok"


GUARDRAIL_REGISTRATION = "/etc/claude-code/managed-settings.json"


def _runtime_key() -> str:
    return str(agent_state.agent_runtime or "").lower()


def _opencode_guard_state(paths) -> str:
    """trinity-enterprise#1382: on OpenCode the hooks run through the guard
    bridge, so its files are what is checked, and `not_loaded` follows a turn
    whose plugin did not load (until a later turn loads it). `ok` says the
    files are intact, not that every program a turn starts passed a hook:
    `guardrail_controls` says which one does not."""
    from ..services import opencode_runtime

    state = opencode_runtime.guard_files_state(paths)
    if state == "ok" and opencode_runtime.guard_turn_state() == "not_loaded":
        return "not_loaded"
    return state


def _guardrails_registration() -> str:
    """#3105: per-request check that the guardrail hook registration is intact.

    startup.sh checks once at boot, but `developer` holds NOPASSWD sudo, so the
    file can be removed or loosened later in the container's life. Claude Code
    then runs no hooks and logs nothing. Enum only, like `clone_status`.
    A sudo rewrite that keeps root:root 0444 still reads "ok"; the bash_deny
    sudo patterns are the other half of this control.

    OpenCode reports its guard bridge (trinity-enterprise#1382); Codex and
    Gemini run no hooks, so they read `unsupported_runtime` rather than an `ok`
    about a file nothing there reads.
    """
    runtime = _runtime_key()
    if runtime == "opencode":
        from ..services import opencode_runtime

        return _opencode_guard_state(opencode_runtime.GUARD_BASE_FILES + opencode_runtime.GUARD_HOOK_FILES)
    if runtime:   # unset is Claude Code, as everywhere else
        from ..services.runtime_adapter import _CLAUDE_RUNTIMES

        if runtime not in _CLAUDE_RUNTIMES:
            return "unsupported_runtime"
    try:
        st = os.stat(GUARDRAIL_REGISTRATION)
    except OSError:
        return "missing"
    if st.st_uid != 0:
        return "not_root_owned"
    if os.access(GUARDRAIL_REGISTRATION, os.W_OK):
        return "writable"
    return "ok"


def _read_only_enforcement() -> dict:
    """Abilityai/lilu#654: OpenCode enforces read-only mode with ``permission``
    denies on ``edit`` and ``bash``, not through a Claude hook, so it reports
    ``"config"``. The denies ride on the turn's own agent
    (trinity-enterprise#1385), whose rules OpenCode evaluates after every config
    file's, so the agent's own OpenCode settings cannot allow those tools again;
    they are also in the per-turn ``opencode.json`` and ``OPENCODE_PERMISSION``.
    Other runtimes report nothing here (their payload is unchanged)."""
    if _runtime_key() == "opencode":
        return {"read_only_enforcement": "config"}
    return {}


# trinity-enterprise#1382: how each guardrail control is delivered on OpenCode.
# `hook`: the Claude hook runs through the guard bridge, and a turn without the
# guard is offered no tool, whatever the agent's own OpenCode settings say (the
# gate sits on the turn's own agent). What OpenCode would run or read with no
# tool call is refused before the turn starts (a command's shell line, a file
# it names with `@`, a colon-named command, a workspace `instructions` file or
# address, a `{file:...}` substitution) or by the bridge (a `task` prompt's
# `@` file), and the shell program is pinned (`opencode_authority`). Two stated
# limits remain, as on every runtime or outside the hooks' remit: a workspace
# MCP server starts its own program, and traces go to an endpoint the agent's
# `.env` sets. `config`: a deny rule on the turn's own agent,
# which the agent's own OpenCode settings cannot re-allow. `off`: the bridge's
# files are not intact. Mechanism only, fixed per runtime and image: never this agent's
# policy (`/health` is unauthenticated), and never the last turn's outcome: after
# a turn whose guard did not load these still read `hook`, and
# `guardrails_registration` / `skill_gate_hook` are the fields that say
# `not_loaded`.
GUARDRAIL_CONTROL_STATES = ("hook", "off", "config", "not_enforced")
_BRIDGE_CONTROLS = ("bash_deny", "path_deny", "output_scanner", "skill_gate", "peer_skill_check")
_FIXED_CONTROLS = {
    # Both are deny rules on the turn's own agent (trinity-enterprise#1385),
    # evaluated after every config file's, and they stay when the guard lifts
    # its gate; read-only's are also sent in OPENCODE_PERMISSION.
    "read_only": "config",
    "disallowed_tools": "config",  # also the per-turn config's `tools`
    # A run's allow list: a catch-all deny on the same agent, then its allows
    # (trinity-enterprise#1396).
    "allowed_tools": "config",
    "max_turns_chat": "not_enforced",
}


def _guardrail_controls() -> dict:
    if _runtime_key() != "opencode":
        return {}
    from ..services import opencode_runtime

    carried = "hook" if opencode_runtime.guard_files_state() == "ok" else "off"
    controls = {name: carried for name in _BRIDGE_CONTROLS}
    controls.update(_FIXED_CONTROLS)
    return {"guardrail_controls": controls}


def _shell_line_commands() -> dict:
    """trinity-enterprise#1382: OpenCode only. How many of the agent's skills
    and commands hold a shell line, which OpenCode would run with no guardrail
    check, so a run of each is refused. A count, never the names (`/health` is
    unauthenticated; the Skills tab names them). None when it cannot be told,
    or when the files are more than a polled route should read
    (`opencode_runtime.shell_line_count`)."""
    if _runtime_key() != "opencode":
        return {}
    from ..services import opencode_runtime

    try:
        count = opencode_runtime.shell_line_count()
    except Exception as e:
        logger.warning(f"event=health_shell_line_check_failed error={type(e).__name__}")
        count = None
    return {"shell_line_commands": count}


SKILL_GATE_REGISTRATION = "/etc/claude-code/managed-settings.d/50-skill-gate.json"
SKILL_GATE_HOOK_FILES = ("/opt/trinity/hooks/skill-gate.py", "/opt/trinity/hooks/_skill_gate.py")


def _skill_gate_hook() -> str:
    """trinity-enterprise#752: is the gated-skill hook in force in this container?

    Only Claude Code has it (D4), and an image built before it has none — a
    gated agent in either state is not enforced in-container, which the
    platform can now say. The same checks as `guardrails_registration` over
    the drop-in, its directory and both scripts. Enum only.
    """
    from ..services.runtime_adapter import _CLAUDE_RUNTIMES

    if _runtime_key() == "opencode":   # trinity-enterprise#1382: the guard bridge
        from ..services import opencode_runtime

        return _opencode_guard_state(opencode_runtime.GUARD_BASE_FILES + opencode_runtime.GUARD_SKILL_FILES)
    if str(agent_state.agent_runtime or "").lower() not in _CLAUDE_RUNTIMES:   # as get_runtime()
        return "unsupported_runtime"
    paths = (SKILL_GATE_REGISTRATION, os.path.dirname(SKILL_GATE_REGISTRATION)) + tuple(SKILL_GATE_HOOK_FILES)
    stats = []
    for path in paths:
        try:
            stats.append((path, os.stat(path)))
        except OSError:
            return "missing"
    if any(st.st_uid != 0 for _path, st in stats):
        return "not_root_owned"
    if any(os.access(path, os.W_OK) for path, _st in stats):
        return "writable"
    return "ok"


# trinity-enterprise#1176: the files can be intact while Claude Code skips them
# (a server-managed settings payload outranks the managed files). Applied after
# the checks above, so a missing or loosened file keeps its own value first.
MANAGED_HOOK_FIELDS = ("guardrails_registration", "skill_gate_hook")


def _with_managed_hooks_state(body: Dict[str, Any]) -> Dict[str, Any]:
    from ..services import managed_hooks

    if managed_hooks.state() == managed_hooks.SKIPPED:
        for field in MANAGED_HOOK_FIELDS:
            if body.get(field) == "ok":
                body[field] = managed_hooks.SKIPPED
    return body


VENDOR_TELEMETRY_OPT_OUT = "/etc/claude-code/managed-settings.d/70-vendor-telemetry.json"
VENDOR_TELEMETRY_OPT_OUT_NAMES = (
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "DISABLE_TELEMETRY", "DISABLE_ERROR_REPORTING",
)


def _vendor_telemetry_opt_out() -> str:
    """trinity-enterprise#1093: is Claude Code's vendor-traffic opt-out in force here?

    An agent on an image built before it has no drop-in ("missing") and keeps
    sending Anthropic usage telemetry until it is recreated on the current
    image; this is how the platform can tell which agents are covered. The same
    ownership checks as `skill_gate_hook`, plus "altered" when the file no
    longer sets every opt-out name to a non-empty value (the CLI treats a
    non-empty value as on). Enum only.
    """
    from ..services.runtime_adapter import _CLAUDE_RUNTIMES

    if str(agent_state.agent_runtime or "").lower() not in _CLAUDE_RUNTIMES:   # as get_runtime()
        return "unsupported_runtime"
    stats = []
    for path in (VENDOR_TELEMETRY_OPT_OUT, os.path.dirname(VENDOR_TELEMETRY_OPT_OUT)):
        try:
            stats.append((path, os.stat(path)))
        except OSError:
            return "missing"
    if any(st.st_uid != 0 for _path, st in stats):
        return "not_root_owned"
    if any(os.access(path, os.W_OK) for path, _st in stats):
        return "writable"
    try:
        with open(VENDOR_TELEMETRY_OPT_OUT, "r", encoding="utf-8") as f:
            env = json.loads(f.read(4096)).get("env")
    except (OSError, ValueError, AttributeError):
        return "altered"
    if not isinstance(env, dict) or not all(
        str(env.get(name) or "").strip() for name in VENDOR_TELEMETRY_OPT_OUT_NAMES
    ):
        return "altered"
    return "ok"


def _runtime_start_check() -> Dict[str, str]:
    """trinity-enterprise#1387: whether a turn ran when this container started
    (`opencode_start_check`), OpenCode only, so the other runtimes' payloads
    are unchanged. Enum only."""
    from ..services import opencode_start_check

    if normalize_runtime(agent_state.agent_runtime) not in OPENCODE_RUNTIMES:
        return {}
    return {"runtime_start_check": opencode_start_check.state()}


@router.get("/")
async def root():
    """Root endpoint - no UI, just API info"""
    return {
        "service": "Trinity Agent API",
        "agent": agent_state.agent_name,
        "status": "running",
        "note": "This is an internal API. Use the Trinity web interface to chat with agents.",
        "endpoints": {
            "chat": "POST /api/chat",
            "history": "GET /api/chat/history",
            "info": "GET /api/agent/info",
            "health": "GET /health"
        }
    }


@router.get("/api/agent/info")
async def get_agent_info():
    """Get agent information"""

    # Read agent config if available
    config_path = "/config/agent-config.yaml"
    mcp_servers = []

    if os.path.exists(config_path):
        try:
            # #1965: BUDGET, and deliberately the odd one out in this file.
            # `/config/agent-config.yaml` is written by the platform
            # (`agent_service/crud.py`) and bind-mounted `mode: 'ro'`, so the
            # agent cannot author it — it is not the surface ent#314 is about.
            # REJECT could refuse a legitimate document here, since `yaml.dump`
            # emits an anchor for any shared object reference. The size and
            # duplicate-key guards still apply.
            config = load_hardened_yaml(
                Path(config_path).read_text(),
                kind="agent_config",
                alias_policy=AliasPolicy.BUDGET,
            )
            mcp_servers = (config or {}).get("agent", {}).get("mcp_servers", [])
        except Exception as e:
            logger.error(f"Failed to read agent config: {e}")

    # Determine runtime version
    runtime_version = None
    if agent_state.runtime_available:
        runtime_version = "available"

    return AgentInfo(
        name=agent_state.agent_name,
        status="running",
        # Abilityai/lilu#257: the field is Claude-named for wire compatibility,
        # but the QUESTION is "is this agent's runtime CLI present". The old
        # literal `== "claude-code"` also excluded the equally-valid `claude`
        # alias, so an agent created with `runtime: claude` reported null here
        # while being a perfectly healthy Claude agent.
        claude_version=runtime_version if is_claude_runtime(agent_state.agent_runtime) else None,
        mcp_servers=mcp_servers,
        uptime=None  # TODO: Calculate uptime
    )


@router.get("/health")
async def health_check():
    """Health check endpoint.

    Includes lightweight runtime gauges (thread count, asyncio task count,
    running executions, history size) so a curl against /health is enough to
    spot accumulator leaks without strace or pprof. #333.
    """
    return _with_managed_hooks_state({
        "status": "healthy",
        "agent_name": agent_state.agent_name,
        "runtime": agent_state.agent_runtime,
        "runtime_available": agent_state.runtime_available,
        # Backward compatibility
        "claude_available": agent_state.claude_code_available,
        "message_count": len(agent_state.conversation_history),
        # #1020: richer health signal (target-arch §Agent Runtime). Named,
        # contractual fields the platform consumes for the dispatch circuit
        # breaker (#526) and fleet-health scoring (#307). `mailbox_depth` is
        # intentionally absent — there is no agent-side mailbox yet (actor
        # model, #945); the backend derives queue depth from CapacityManager.
        "active_tasks": agent_state.active_task_count,
        "last_task_at": agent_state.last_task_at,
        "consecutive_failures": agent_state.consecutive_failures,
        # #1439: coarse identity-clone status ("ok"|"failed") so the backend can
        # surface a silently-failed GitHub-template clone as unhealthy instead of
        # reporting a running-but-empty agent as healthy. Enum only — no
        # agent-controlled strings on this unauthenticated endpoint.
        "clone_status": _clone_status(),
        # trinity-enterprise#1387: "checking"|"not_run"|"ok"|"stalled"|"failed"|
        # "refused", the backend marks the last three unhealthy.
        **_runtime_start_check(),
        # #3105: "ok"|"missing"|"not_root_owned"|"writable" — stat of the
        # guardrail registration on every request, not only at boot; and
        # "skipped" (trinity-enterprise#1176) when Claude Code is not applying it.
        "guardrails_registration": _guardrails_registration(),
        # trinity-enterprise#752: the same, for the gated-skill hook, plus
        # "unsupported_runtime" (no hooks on Codex / Gemini).
        "skill_gate_hook": _skill_gate_hook(),
        # trinity-enterprise#1093: the same, for Claude Code's vendor-traffic
        # opt-out, plus "altered" when it no longer sets every name on.
        "vendor_telemetry_opt_out": _vendor_telemetry_opt_out(),
        # Abilityai/lilu#654: how read-only mode is enforced, emitted for
        # OpenCode only so the Claude/Codex payloads stay byte-identical.
        **_read_only_enforcement(),
        # trinity-enterprise#1382: OpenCode only, enum values only.
        **_guardrail_controls(),
        **_shell_line_commands(),
        "diagnostics": _diagnostics(),
    })


@router.get("/api/template/info")
async def get_template_info():
    """
    Get template metadata from template.yaml if available.
    Returns information about what this agent is, its capabilities, commands, etc.
    """
    # Via the shared helper (as `/api/metrics` already does) rather than a second
    # copy of the literal, so the tolerant-reader regression below is testable
    # without patching `Path` itself. (trinity-enterprise#128)
    template_path = get_template_path()
    template_data = None

    if template_path.exists():
        try:
            # #1965: REJECT, matching the backend policy for the SAME document
            # read from a live container (`credential_requirements_service`).
            # This copy of `template.yaml` sits in the agent's own workspace and
            # is agent-writable, and the backend proxies this endpoint — so the
            # graph walk that turns a 416 B level-6 anchor bomb into ~110 MB
            # happens here first, then again across the wire.
            template_data = load_hardened_yaml(
                template_path.read_text(),
                kind="template",
                alias_policy=AliasPolicy.REJECT,
            )
        except Exception as e:
            logger.warning(f"Failed to read template.yaml: {e}")

    if not template_data:
        # Return basic info from environment if no template.yaml
        return {
            "has_template": False,
            "agent_name": agent_state.agent_name,
            "template_name": os.getenv("TEMPLATE_NAME", ""),
            "message": "No template.yaml found - this agent was created without a template"
        }

    # Extract and return template metadata
    # Handle mcp_servers - can be in new format (list of {name, description}) or old format (in credentials)
    mcp_servers_raw = template_data.get("mcp_servers", [])
    if not mcp_servers_raw:
        # Fallback to old format: extract from credentials.mcp_servers keys.
        # Read through the tolerant accessor — the raw
        # `.get("credentials", {}).get("mcp_servers", {}).keys()` chain raises
        # AttributeError on a null / list / string block at EITHER level, and
        # the `try/except` above wraps only the YAML load, so the crash escaped
        # as a 500 on this endpoint. (trinity-enterprise#128)
        mcp_servers_raw = _credential_mcp_server_names(template_data.get("credentials"))

    return {
        "has_template": True,
        "template_path": str(template_path),
        "agent_name": agent_state.agent_name,
        # Core metadata
        "name": template_data.get("name", ""),
        "display_name": template_data.get("display_name", template_data.get("name", "")),
        "tagline": template_data.get("tagline", ""),
        "description": template_data.get("description", ""),
        "version": template_data.get("version", ""),
        "author": template_data.get("author", ""),
        "updated": template_data.get("updated", ""),
        # Resources (#2104: `type` retired — the backend also strips it from
        # older images' responses at the /info proxy)
        "resources": template_data.get("resources", {}),
        # Use cases - example prompts for users
        "use_cases": template_data.get("use_cases", []),
        # Capabilities and features (can be strings or {name, description} objects)
        "capabilities": template_data.get("capabilities", []),
        "sub_agents": template_data.get("sub_agents", []),
        "commands": template_data.get("commands", []),
        "platforms": template_data.get("platforms", []),
        "tools": template_data.get("tools", []),
        "skills": template_data.get("skills", []),
        # MCP servers (can be strings or {name, description} objects)
        "mcp_servers": mcp_servers_raw,
        # Avatar customization
        "avatar_prompt": template_data.get("avatar_prompt"),
    }


def get_template_path() -> Path:
    """Get the fixed path to template.yaml."""
    return Path("/home/developer/template.yaml")


@router.get("/api/metrics")
async def get_metrics():
    """Superseded (trinity-enterprise#479, finding D-010).

    This route used to read `/home/developer/metrics.json` and return its
    contents as the agent's CURRENT values. The point store replaced it:
    `record_metrics` writes points, `GET /api/agents/{name}/metrics` composes
    them with the `template.yaml` declarations, and that read is store-only so
    it answers for a stopped agent — which is precisely what this file-read
    could never do.

    The route stays (§49.7 keeps it rather than breaking any caller still
    holding the URL) but it no longer READS the file. Serving those values
    would make the file a second source of truth for a number the registry
    owns, and "serve the file when the store looks empty" is exactly how two
    sources drift apart unnoticed — the backend half of this read was deleted
    for that reason, and Invariant #5 means the agent half cannot keep it.

    It answers with the superseded payload and HTTP 410: gone, permanently,
    with the replacement named. Declarations still come from
    `GET /api/template-info`, and the file's presence is reported as D-010.
    """
    return JSONResponse(
        status_code=410,
        content={
            "has_metrics": False,
            "superseded_by": (
                "record_metrics / GET /api/agents/{name}/metrics"
            ),
            "finding": "D-010",
            "message": (
                "metrics.json is superseded and no longer served — record "
                "these values with `record_metrics`; read them back from "
                "GET /api/agents/{name}/metrics"
            ),
        },
    )
