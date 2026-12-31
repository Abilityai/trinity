"""
Agent Service Helpers - Shared utility functions.

Contains functions used across multiple agent operations.
"""
import fnmatch
import json
import logging
import re
import asyncio
from typing import Optional, List, Callable, Any, Literal, Tuple

import docker
import httpx
from fastapi import HTTPException

from models import User, AgentStatus
from database import db
from dependencies import principal_reach
from db.agents import SYSTEM_AGENT_NAME
from db.permissions import OwnerBoundUnreadable
from services.docker_service import (
    docker_client,
    list_all_agents,
    list_all_agents_fast,
    get_agent_container,
    agent_container_states,
)
from services.docker_utils import volume_get, image_get
from services.agent_auth import derive_agent_token, merge_auth_headers
from services.settings_service import get_anthropic_api_key, get_github_pat, get_agent_full_capabilities, settings_service
from utils.helpers import sanitize_agent_name
from services import tool_access_profiles
from services.agent_service import folder_volumes  # #1669
from services import model_source_provider  # trinity-enterprise#1597

logger = logging.getLogger(__name__)

# SEC-172: Default allowlist of permitted Docker base images (fnmatch patterns)
DEFAULT_BASE_IMAGE_ALLOWLIST = [
    "trinity-agent-base:*",
]

# #1187: runtime classification. Subscriptions are Claude-OAuth tokens, so the
# auto-assign (crud) and the CLAUDE_CODE_OAUTH_TOKEN / ANTHROPIC_API_KEY juggle
# (lifecycle recreate) apply ONLY to the Claude Code runtime. Gemini and Codex
# bring their own credentials via .env (CRED-002).
CLAUDE_RUNTIME_NAMES = frozenset({"claude-code", "claude"})


def is_claude_runtime(runtime: Optional[str]) -> bool:
    """True for the Claude Code runtime, INCLUDING the default (unset/empty →
    claude-code). Non-Claude runtimes (gemini-cli, gemini, codex) return False.
    """
    return (runtime or "claude-code").lower() in CLAUDE_RUNTIME_NAMES


# #1187: every runtime the platform can launch. Mirrors the agent-side
# `runtime_adapter.KNOWN_RUNTIMES` (which lives in the base image and isn't
# importable from the backend). Keep the two in sync when adding a runtime.
KNOWN_RUNTIME_NAMES = CLAUDE_RUNTIME_NAMES | frozenset(
    {"gemini-cli", "gemini", "codex", "opencode"}
)

# Abilityai/lilu#257: OpenCode's `-m` takes `provider/model`, not a bare model
# id. A bare id is not simply rejected — it is AMBIGUOUS, and the CLI's own
# complaint arrives one container spawn and one failed turn later, attributed
# to the agent rather than to the create request that caused it. Validated at
# the boundary instead, with a named 400. Mirrors
# `agent_server/services/opencode_runtime.py::validate_provider_model`; the
# backend cannot import the base image, so the two are a parity pair.
_OPENCODE_MODEL_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][\w./:@+-]*$"
)


def validate_runtime_model(runtime: Optional[str], model: Optional[str]) -> None:
    """Reject a runtime-model pairing the runtime cannot accept.

    Only OpenCode constrains the SHAPE today. Empty/unset is always valid — it
    means "no pin", and the CLI's own default applies.

    Raises:
        HTTPException(400): with a reason naming what is wrong and what a
            valid id looks like.
    """
    if not model or (runtime or "").lower() != "opencode":
        return
    candidate = model.strip()
    if "/" not in candidate:
        raise HTTPException(
            status_code=400,
            detail=(
                f"OpenCode model {model!r} is missing a provider prefix. Use "
                "'provider/model' (e.g. 'anthropic/claude-sonnet-5', "
                "'ollama/qwen3.6:27b')."
            ),
        )
    if not _OPENCODE_MODEL_RE.match(candidate):
        raise HTTPException(
            status_code=400,
            detail=(
                f"OpenCode model {model!r} is not a valid 'provider/model' "
                "identifier: both halves must be non-empty and the provider may "
                "contain only letters, digits, '.', '_' and '-'."
            ),
        )


def validate_runtime(runtime: Optional[str]) -> None:
    """Reject an unknown ``runtime`` at create time.

    The agent-side ``get_runtime()`` already fails loud on a bad
    ``AGENT_RUNTIME``, but only when the container boots — by then the agent
    exists and the failure is a cryptic crash-loop. Catching a typo'd
    ``runtime:`` here turns it into a clear 400 at creation. Unset/empty is
    valid (defaults to claude-code).

    Raises:
        HTTPException(400): if ``runtime`` is set to an unrecognized value.
    """
    if not runtime:
        return
    if runtime.lower() not in KNOWN_RUNTIME_NAMES:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unknown runtime {runtime!r}. "
                f"Supported runtimes: {sorted(KNOWN_RUNTIME_NAMES)}."
            ),
        )


def is_system_agent_name(agent_name: str) -> bool:
    """#1816: is this the platform orchestrator (``trinity-system``)?

    Deliberately a **name** test, not ``db.is_system_agent`` (which also honours
    the ``is_system`` ownership flag and does a DB round-trip). Three reasons:

    * It must be **deterministic and unfailable** — it gates a config predicate
      and a recreate override, and the two must agree on every call. A DB read
      can fail, and a failure that flips this answer would either recreate the
      orchestrator or leak full capabilities.
    * It must **not widen**. Exempting the capabilities predicate for any
      ``is_system``-flagged row would let such an agent keep FULL_CAPABILITIES
      after an admin sets the fleet default to ``false`` — a security-relevant
      widening this issue has no business making.
    * ``SYSTEM_AGENT_NAME`` is exactly what ``_create_system_agent`` writes and
      what the recreate override must honour, so the name IS the contract.

    THE shared helper: `check_full_capabilities_match` (checker),
    `recreate_container_with_updated_config`'s `full_capabilities` override
    (writer) and `start_agent_internal`'s AC2 gate all route through it, so
    they can never disagree about who the system agent is.
    """
    return agent_name == SYSTEM_AGENT_NAME


def validate_base_image(image: str) -> None:
    """
    Validate that a Docker base image is on the allowlist.

    Checks against the admin-configurable 'base_image_allowlist' setting,
    falling back to DEFAULT_BASE_IMAGE_ALLOWLIST.

    Raises:
        HTTPException(403): If image is not on the allowlist.
    """
    # Load allowlist from settings, fall back to default
    allowlist_json = settings_service.get_setting("base_image_allowlist")
    if allowlist_json:
        try:
            allowlist = json.loads(allowlist_json)
            if not isinstance(allowlist, list):
                logger.warning("base_image_allowlist setting is not a list, using default")
                allowlist = DEFAULT_BASE_IMAGE_ALLOWLIST
        except json.JSONDecodeError:
            logger.warning("base_image_allowlist setting is invalid JSON, using default")
            allowlist = DEFAULT_BASE_IMAGE_ALLOWLIST
    else:
        allowlist = DEFAULT_BASE_IMAGE_ALLOWLIST

    for pattern in allowlist:
        if fnmatch.fnmatch(image, pattern):
            return

    logger.warning(
        "Blocked agent creation with disallowed base image: %s (allowlist: %s)",
        image, allowlist,
    )
    raise HTTPException(
        status_code=403,
        detail=f"Base image '{image}' is not in the allowed image list. "
        f"Allowed patterns: {allowlist}"
    )


async def agent_http_request(
    agent_name: str,
    method: str,
    path: str,
    max_retries: int = 3,
    retry_delay: float = 1.0,
    timeout: float = 30.0,
    **kwargs
) -> httpx.Response:
    """
    Make an HTTP request to an agent's internal server with retry logic.

    This handles the common case where an agent container is running but
    its internal HTTP server is not yet ready to accept connections.

    Args:
        agent_name: Name of the agent
        method: HTTP method (GET, POST, etc.)
        path: URL path (e.g., /api/files)
        max_retries: Number of retry attempts
        retry_delay: Seconds between retries (doubles each retry)
        timeout: Request timeout in seconds
        **kwargs: Additional arguments passed to httpx request

    Returns:
        httpx.Response object

    Raises:
        httpx.ConnectError: If all connection attempts fail
        httpx.TimeoutException: If request times out
    """
    agent_url = f"http://agent-{agent_name}:8000{path}"

    # #1159: stamp the per-agent auth token (overriding any caller-supplied
    # value case-insensitively) so every retry attempt carries it.
    kwargs["headers"] = merge_auth_headers(agent_name, kwargs.get("headers"))

    last_error = None
    for attempt in range(max_retries):
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.request(method, agent_url, **kwargs)
                return response
        except httpx.ConnectError as e:
            last_error = e
            if attempt < max_retries - 1:
                delay = retry_delay * (2 ** attempt)  # Exponential backoff
                logger.debug(
                    f"Agent {agent_name} connection failed (attempt {attempt + 1}/{max_retries}), "
                    f"retrying in {delay}s..."
                )
                await asyncio.sleep(delay)
            else:
                logger.warning(
                    f"Agent {agent_name} connection failed after {max_retries} attempts: {e}"
                )

    # All retries exhausted
    raise last_error or httpx.ConnectError(f"Failed to connect to agent {agent_name}")


def visible_agent_names(current_user: User) -> Optional[set]:
    """The agents this caller may see named, resolved from the DB (ent#384).

    Returns None for an admin (no filter), else the set of agent names the
    caller owns or has been shared. Extracted from `routers/skills.py` in #471
    (second consumer: the subscription-pressure batch endpoint) so the pure-DB
    visible-set rule has ONE home.

    **Deliberately not `accessible_agent_names` below**, which resolves
    through `get_accessible_agents` → `list_all_agents_fast()`, i.e. a Docker
    `containers.list()` that returns `[]` when the daemon is unreachable or
    the socket is denied — logged only as a throttled WARNING (#1131). Routed
    through it, a Docker fault would answer a batch read with an empty set for
    every non-admin — a confident wrong zero arriving through the *access*
    layer, where a store-level "a failed fetch is not an empty result" rule
    structurally cannot catch it (changing `DOCKER_GID` is enough to trigger
    it). `db.get_all_agent_metadata()` is one pure-DB batch query already
    carrying `owner_username`, `is_shared_with_user` and `WHERE ao.deleted_at
    IS NULL`. Access semantics are identical — admin ⇒ all, else owned ∪
    shared — except the DB set also contains the caller's OWN agents that
    currently have no container (#1747 documents that state as routine). It
    never contains somebody else's agent.

    An agent key gets its reach, never None (trinity-enterprise#872).
    """
    reach = principal_reach(current_user)
    if reach is not None:
        return reach
    if current_user.role == "admin":
        return None
    metadata = db.get_all_agent_metadata(current_user.email or "")
    return {
        name
        for name, meta in metadata.items()
        if meta.get("owner_username") == current_user.username
        or meta.get("is_shared_with_user")
    }


def get_accessible_agents(current_user: User) -> list:
    """
    Get list of all agents accessible to the current user.

    Helper function for use by other routers that need agent access control.
    Returns list of agent dictionaries with ownership metadata.

    OPTIMIZED: Uses batch query to fetch all metadata in 2 queries total
    instead of 8-10 queries per agent (N+1 problem fix).

    An agent key sees only its reach (trinity-enterprise#872): it carries its
    owner's role, so the admin branch below would otherwise list every agent.
    """
    reach = principal_reach(current_user)

    # Fast Docker call (no stats) - avoids slow Docker API calls
    all_agents = list_all_agents_fast()

    # Single query for user info
    user_data = db.get_user_by_username(current_user.username)
    if not user_data:
        return []

    is_admin = user_data["role"] == "admin"
    user_email = user_data.get("email")

    # SINGLE batch query for ALL agent metadata (N+1 fix)
    all_metadata = db.get_all_agent_metadata(user_email)

    accessible_agents = []
    for agent in all_agents:
        agent_dict = agent.dict() if hasattr(agent, 'dict') else dict(agent)
        agent_name = agent_dict.get("name")
        if reach is not None and agent_name not in reach:
            continue

        # Get metadata from batch result (not individual queries)
        metadata = all_metadata.get(agent_name)

        # Handle orphaned agents (exist in Docker but not in DB)
        if not metadata:
            # Only admin can see orphaned agents
            if not is_admin:
                continue
            # Show with minimal info
            agent_dict["owner"] = None
            agent_dict["is_owner"] = False
            agent_dict["is_shared"] = False
            agent_dict["is_system"] = False
            agent_dict["autonomy_enabled"] = False
            agent_dict["read_only_enabled"] = False
            agent_dict["tool_access_profile"] = tool_access_profiles.FULL
            agent_dict["github_repo"] = None
            agent_dict["memory_limit"] = None
            agent_dict["cpu_limit"] = None
            accessible_agents.append(agent_dict)
            continue

        # Access control check using batch data
        owner_username = metadata.get("owner_username")
        is_owner = owner_username == current_user.username
        is_shared = bool(metadata.get("is_shared_with_user"))

        # Skip if no access (not admin, not owner, not shared)
        if not (is_admin or is_owner or is_shared):
            continue

        # Populate agent dict from batch metadata
        agent_dict["owner"] = owner_username
        agent_dict["is_owner"] = is_owner
        agent_dict["is_shared"] = is_shared and not is_owner and not is_admin
        agent_dict["is_system"] = metadata.get("is_system", False)
        agent_dict["autonomy_enabled"] = metadata.get("autonomy_enabled", False)
        agent_dict["read_only_enabled"] = metadata.get("read_only_enabled", False)
        # trinity-enterprise#341: the list's Read-only toggle shows ON for the
        # Strict read-only profile only — the same resolver as the detail page.
        agent_dict["tool_access_profile"] = tool_access_profiles.resolve(
            metadata.get("guardrails_config"), metadata.get("read_only_enabled", False))["profile"]
        agent_dict["github_repo"] = metadata.get("github_repo")
        agent_dict["memory_limit"] = metadata.get("memory_limit")
        agent_dict["cpu_limit"] = metadata.get("cpu_limit")
        agent_dict["mcp_exposed"] = metadata.get("mcp_exposed", False)  # #846
        agent_dict["a2a_exposed"] = metadata.get("a2a_exposed", False)  # ent#157

        # Avatar URL (AVATAR-001)
        avatar_updated_at = metadata.get("avatar_updated_at")
        agent_dict["avatar_url"] = (
            f"/api/agents/{agent_name}/avatar?v={avatar_updated_at}"
            if avatar_updated_at else None
        )

        accessible_agents.append(agent_dict)

    # trinity-enterprise#1486: an agent with a live row and no container (just recovered: #834 recovery is
    # metadata-only, the container comes back at start; or a container pruned, #1747) is listed as stopped
    # with `needs_start`, the shape `GET /api/agents/{name}` already answers, so it can be seen and started.
    # Only when Docker answered (#2196): with Docker unreadable nothing is made up.
    listed = {a.get("name") for a in accessible_agents} | {
        (a.dict() if hasattr(a, "dict") else dict(a)).get("name") for a in all_agents}
    missing = [n for n in all_metadata if n not in listed and (reach is None or n in reach)]
    if missing:
        states = agent_container_states()
        for agent_name in (missing if states is not None else []):
            if agent_name in states:
                continue
            metadata = all_metadata[agent_name]
            owner_username = metadata.get("owner_username")
            is_owner = owner_username == current_user.username
            is_shared = bool(metadata.get("is_shared_with_user"))
            if not (is_admin or is_owner or is_shared):
                continue
            accessible_agents.append({
                "name": agent_name, "status": "stopped", "port": 0, "created": metadata.get("created_at"),
                "resources": {}, "container_id": None, "template": None, "runtime": "claude-code",
                "base_image_version": None, "kind": None, "needs_start": True,
                "owner": owner_username, "is_owner": is_owner,
                "is_shared": is_shared and not is_owner and not is_admin,
                "is_system": metadata.get("is_system", False),
                "autonomy_enabled": metadata.get("autonomy_enabled", False),
                "read_only_enabled": metadata.get("read_only_enabled", False),
                "tool_access_profile": tool_access_profiles.resolve(
                    metadata.get("guardrails_config"), metadata.get("read_only_enabled", False))["profile"],
                "github_repo": metadata.get("github_repo"), "memory_limit": metadata.get("memory_limit"),
                "cpu_limit": metadata.get("cpu_limit"), "mcp_exposed": metadata.get("mcp_exposed", False),
                "a2a_exposed": metadata.get("a2a_exposed", False), "avatar_url": None,
            })

    return accessible_agents


def accessible_agent_names(current_user: User) -> Optional[List[str]]:
    """Return the set of agent names the caller may access, for SQL IN filters.

    Returns None for admins (no filter — see every agent).
    Returns a list (possibly empty) for non-admins.
    Used by fleet-level endpoints that filter schedule_executions by agent_name.

    An agent key gets its reach, from the DB, never None (trinity-enterprise#872),
    so `narrow_to_agent` access-gates its `?agent=` and a stopped child's
    history still shows.
    """
    reach = principal_reach(current_user)
    if reach is not None:
        return sorted(reach)
    if current_user.role == "admin":
        return None
    return [a["name"] for a in get_accessible_agents(current_user)]


def viewer_own_rows(current_user: User) -> tuple:
    """`(own_rows_user_id, own_rows_exempt_agents)` for a fleet-level read of
    executions or activity (trinity-enterprise#875).

    The fleet routes span every agent the caller can reach, and the answer is
    per agent: on an agent the caller OWNS (or as an admin) every row is theirs
    to see; on any other agent they can reach, just the rows they started.

    The rule is written as an EXEMPTION list, not a list of the agents to narrow:
    narrowing is the default and only an agent the caller provably owns escapes
    it. An agent that is reachable but missing from the owned list (a stale
    roster, a metadata gap) is therefore narrowed, never shown in full — the
    failure direction is "too few rows", not "everyone's rows".

    * `(None, None)` — no narrowing: an admin person, and the system, ops and
      connector keys.
    * `(uid, [owned names])` — narrow every agent except those the caller owns.
      An AGENT's key reads this way too (trinity-enterprise#1844): its owner's
      rows, in full on its own agent and on the agents in its reach that its
      owner is the RECORDED owner of — never by the owner's admin role, and
      never the system agent. In a shared person's turn it reads
      `(that person, [])` instead (ent#926, `acting_turn_user_id`).
    * `(uid, [])` — narrow on EVERY agent: a principal this module does not list
      as a key (fails closed, like `viewer_principal_kind`'s "other").

    `uid` is `NO_ROWS_USER_ID` when the principal has no usable id, which
    matches no row — a missing id never reads as "no filter"."""
    from dependencies import (
        NO_ROWS_USER_ID, acting_turn_user_id, agent_principal_name, is_fleet_admin,
        viewer_principal_kind,
    )

    kind = viewer_principal_kind(current_user)
    key_agent = None
    if kind == "key":
        # ent#926: an agent's key in a shared person's turn reads that person's
        # rows on every agent; none is exempt (the key owner's agents are not theirs).
        acting = acting_turn_user_id(current_user)
        if acting is not None:
            return acting, []
        key_agent = agent_principal_name(current_user)
        if key_agent is None:
            return None, None      # the system, ops and connector keys name no agent
    uid = getattr(current_user, "id", None)
    uid = uid if isinstance(uid, int) and not isinstance(uid, bool) and uid > 0 else NO_ROWS_USER_ID
    if kind == "other":
        return uid, []
    if is_fleet_admin(current_user):
        return None, None
    # `is_owner` is `owner_username` equality (`get_accessible_agents`), so an
    # agent key's exemptions are the agents its owner is the recorded owner of.
    # The system agent is an admin's by record and is never one of them.
    if key_agent:
        # An agent key's reach comes from the database, so this is the one
        # roster read on its fleet lists. One that fails is the lower tier:
        # exempt only on its own agent, never the full view, never a 500.
        try:
            roster = get_accessible_agents(current_user)
        except Exception:  # noqa: BLE001 — fail closed: the owner's rows only
            logger.warning("[ent#1844] roster read failed; an agent key's fleet read is narrowed "
                           "to its own agent", exc_info=True)
            roster = []
    else:
        roster = get_accessible_agents(current_user)
    owned = [a["name"] for a in roster
             if a.get("is_owner") and not (key_agent and a.get("is_system"))]
    if key_agent and key_agent not in owned:
        owned.append(key_agent)    # its own agent, whatever the roster missed
    return uid, owned


def acting_person_agents(current_user: User, agent_names: Optional[List[str]]) -> Optional[List[str]]:
    """The agent set of a fleet read, cut to what an agent key's acting person
    may open (trinity-enterprise#1148, AC3 — `viewer_row_scope`'s fence for the
    fleet routes). `viewer_own_rows` narrows such a key to the person's rows on
    its whole reach, and a callee the key's agent delegated to records that
    person on an agent they cannot open. Unchanged outside a person's turn; an
    unreadable lookup drops the agent, and an unbounded set reads nothing."""
    import dependencies

    acting = dependencies.acting_turn_user_id(current_user)
    if acting is None or acting == dependencies.NO_ROWS_USER_ID:
        return agent_names
    if agent_names is None:
        return []
    return [a for a in agent_names if dependencies._acting_person_may_open(acting, a)]


def narrow_to_agent(
    agent_names: Optional[List[str]], agent: Optional[str]
) -> Optional[List[str]]:
    """Narrow an accessible-agent set to a single agent when ``?agent=`` is set.

    Relocated from ``routers/executions.py`` (#1310) so both ``executions`` and
    ``reports`` consume it from the service layer rather than a router→router
    import. Semantics unchanged: no filter → pass through; admin (``None``) →
    the single agent; non-admin → the agent only if it is in the accessible set.
    """
    if not agent:
        return agent_names
    if agent_names is None:
        return [agent]  # admin: any single agent is fine
    return [agent] if agent in agent_names else []  # non-admin: access-gate


# `agent_names` on a fleet read (#3300, the trinity-enterprise#815 shape): the
# MCP passes its own permit set, one query parameter per name. Bounded so a
# request line stays well inside every HTTP server's limit.
AGENT_NAMES_MAX = 500


def narrow_to_names(
    agent_names: Optional[List[str]], wanted: Optional[List[str]]
) -> Optional[List[str]]:
    """Narrow an accessible-agent set to the names a caller asked for.

    Only ever NARROWS: intersected with what the caller may see, or taken as
    given when the caller sees every agent (``agent_names is None``, an admin).
    ``wanted is None`` passes through. Narrowing for COMPLETENESS, not an
    authorization point: the cut a route makes at ``limit`` is then made over
    exactly the rows the caller will keep, so a short page means nothing else
    matched. Raises ``ValueError`` (the route's 422) for more than
    ``AGENT_NAMES_MAX`` names or a blank one.
    """
    if wanted is None:
        return agent_names
    if len(wanted) > AGENT_NAMES_MAX:
        raise ValueError(f"agent_names: at most {AGENT_NAMES_MAX} names")
    if any(not name or not name.strip() for name in wanted):
        raise ValueError("agent_names: a blank name is not allowed")
    if agent_names is None:
        return sorted(set(wanted))
    return sorted(set(agent_names) & set(wanted))


def sanitize_and_validate_name(name: str) -> str:
    """
    Sanitize and validate an agent name.

    Args:
        name: Raw agent name

    Returns:
        Sanitized agent name

    Raises:
        ValueError: If name is invalid after sanitization
    """
    sanitized = sanitize_agent_name(name)
    if not sanitized:
        raise ValueError("Invalid agent name - must contain at least one alphanumeric character")
    return sanitized


def get_agents_by_prefix(prefix: str) -> List[AgentStatus]:
    """
    Get all agents that match a base name prefix.

    Matches:
    - Exact name (e.g., "my-agent")
    - Versioned names (e.g., "my-agent-2", "my-agent-3")

    Args:
        prefix: Base agent name to match

    Returns:
        List of matching AgentStatus objects

    Uses list_all_agents_fast() for performance.
    """
    all_agents = list_all_agents_fast()
    matching = []

    for agent in all_agents:
        name = agent.name
        if name == prefix:
            matching.append(agent)
        elif name.startswith(f"{prefix}-"):
            # Check if suffix is a version number
            suffix = name[len(prefix) + 1:]
            if suffix.isdigit():
                matching.append(agent)

    return matching


def get_next_version_name(base_name: str) -> str:
    """
    Get next available version name for an agent.

    Pattern: {base-name} -> {base-name}-2 -> {base-name}-3

    Args:
        base_name: Base agent name

    Returns:
        Next available version name
    """
    existing = get_agents_by_prefix(base_name)

    if not existing:
        return base_name

    # Find highest version number
    max_version = 1
    for agent in existing:
        if agent.name == base_name:
            max_version = max(max_version, 1)
        elif agent.name.startswith(f"{base_name}-"):
            suffix = agent.name[len(base_name) + 1:]
            try:
                v = int(suffix)
                max_version = max(max_version, v)
            except ValueError:
                pass

    return f"{base_name}-{max_version + 1}"


def get_latest_version(base_name: str) -> Optional[AgentStatus]:
    """
    Get the most recent version of an agent.

    Args:
        base_name: Base agent name

    Returns:
        Most recent AgentStatus or None if no versions exist
    """
    existing = get_agents_by_prefix(base_name)
    if not existing:
        return None

    # Sort by version number (highest first)
    def get_version(agent):
        if agent.name == base_name:
            return 1
        suffix = agent.name[len(base_name) + 1:]
        try:
            return int(suffix)
        except ValueError:
            return 0

    return max(existing, key=get_version)


_SHARED_IN_PREFIX = "/home/developer/shared-in/"


def shared_folder_mount_mode(owner_username: Optional[str], source_agent: str) -> Optional[str]:
    """The mode a consumer owned by ``owner_username`` mounts ``source_agent``'s
    shared folder with (core-agent.md §9.3 FR-1), read live: ``"rw"`` when the
    owner may manage the source (its owner or an admin), ``"ro"`` when the owner
    can only open it (a share), ``None`` when the owner cannot open it or there
    is no owner. The edge is checked by the caller (`consumed_shared_folders`).
    """
    if not owner_username:
        return None
    if db.can_user_share_agent(owner_username, source_agent):
        return "rw"
    if db.can_user_access_agent(owner_username, source_agent):
        return "ro"
    return None


def consumed_shared_folders(agent_name: str, owner_username: Optional[str] = None) -> List[Tuple[str, str]]:
    """``(source agent, mode)`` for every shared folder ``agent_name`` mounts.

    The one rule the create path, the rebuild tail, the start-time drift check
    and the folder routes read: a source that exposes, that this agent holds the
    permission edge to, with the mode `shared_folder_mount_mode` gives its owner.
    ``owner_username`` is passed only by the create path, which builds mounts
    before the ownership row exists; everyone else reads the live owner, and an
    agent with no owner mounts nothing.

    Raises `OwnerBoundUnreadable` when the edges' owner bound could not be read
    (trinity#5380). That is not "mounts nothing": each caller decides. The
    drift check and the rebuild tail keep what the container had, but only
    for a source this agent still holds the permission to and that still
    exposes (`shared_folders_kept_on_unknown`; `strict` raises), the create
    path builds without them, and the folder routes answer 503.
    """
    creating = owner_username is not None
    if not creating:
        owner = db.get_agent_owner(agent_name)
        owner_username = owner.get("owner_username") if owner else None
    if not owner_username:
        return []
    # The edge's owner bound (trinity#4577) reads the recorded owner, so the
    # create path hands it the creator too.
    sources = (db.get_available_shared_folders(agent_name, owner_username=owner_username)
               if creating else db.get_available_shared_folders(agent_name))
    out = []
    for source_agent in sources:
        mode = shared_folder_mount_mode(owner_username, source_agent)
        if mode:
            out.append((source_agent, mode))
    return out


def shared_folders_kept_on_unknown(agent_name: str, mounts) -> List[Tuple[str, str]]:
    """``(source, mode)`` for each ``shared-in`` mount in ``mounts`` (a
    container's Docker ``Mounts``) whose source still exposes and to which
    ``agent_name`` still holds the permission edge, with the mode it is
    mounted with.

    What a container keeps when its owner bound cannot be read (trinity#5380):
    an unknown answer must not take a folder away (#2196), but the edge and the
    Expose toggle are read on their own, so a folder they no longer allow is
    not kept. Ending a share removes the edge in the same step (§9.3 FR-3), so
    an ended share is never kept; an owner who lost access another way keeps
    the next-start rule (§9.3, stated limit 3). Nothing is added that the
    container did not have. Raises whatever those two reads raise.
    """
    mounted = {}
    for m in mounts or []:
        dest = m.get("Destination") or ""
        if dest.startswith(_SHARED_IN_PREFIX):
            mounted[dest] = bool(m.get("RW", True))
    if not mounted:
        return []
    permitted = set(db.get_permitted_agents(agent_name))
    out = []
    for source_agent in db.get_agents_exposing_folders():
        if source_agent == agent_name or source_agent not in permitted:
            continue
        path = db.get_shared_mount_path(source_agent)
        if path in mounted:
            out.append((source_agent, "rw" if mounted[path] else "ro"))
    return out


def _current_source_name(mounted_as: str) -> Optional[str]:
    """The live agent whose shared folder is mounted at ``shared-in/<mounted_as>``:
    the agent of that name, or the agent renamed away from that name that still
    keeps its volumes under it (`db.get_volume_base_holder`). None when there
    is neither."""
    if not mounted_as:
        return None
    if db.get_agent_owner(mounted_as) is not None:
        return mounted_as
    holder = db.get_volume_base_holder(mounted_as) or {}
    renamed = holder.get("agent_name")
    return renamed if renamed and db.get_agent_owner(renamed) is not None else None


def shared_folder_mounts_beyond_authority(container, agent_name: str) -> List[Tuple[str, Optional[str]]]:
    """``(source, mode)`` for each ``shared-in`` mount on ``container`` that gives
    more than the consumer owner's current authority on that source allows
    (core-agent.md §9.3 FR-4): read-write where `shared_folder_mount_mode` says
    ``"ro"``, or any mount where it says ``None``.

    Authority only: the edge and the source's Expose toggle are not read here,
    so an owner who removes their own edge or turns Expose off keeps the
    next-start rule (ent#739). A source renamed since the container was built
    is reported under its current name: the mount keeps the name it was built
    with, and a rename keeps the source's volumes (#1664), so the mounted
    folder is still that agent's. Nothing is reported for an agent with no
    owner row (mid-creation, or orphaned) or for a source that no longer
    exists: both are left to the consumer's next start, as before.
    """
    owner = db.get_agent_owner(agent_name)
    owner_username = owner.get("owner_username") if owner else None
    if not owner_username:
        return []
    out = []
    for m in (container.attrs or {}).get("Mounts", []) or []:
        dest = m.get("Destination") or ""
        if not dest.startswith(_SHARED_IN_PREFIX):
            continue
        source_agent = _current_source_name(dest[len(_SHARED_IN_PREFIX):])
        if not source_agent:
            continue
        mode = shared_folder_mount_mode(owner_username, source_agent)
        if mode is None or (mode == "ro" and bool(m.get("RW", True))):
            out.append((source_agent, mode))
    return sorted(out)


async def check_shared_folder_mounts_match(container, agent_name: str, *, strict: bool = False) -> bool:
    """
    Check if container's shared folder mounts match the current config.
    Returns True if mounts are correct, False if recreation needed.

    ``strict`` (trinity-enterprise#695, keyword-only, default False so the
    start path is unchanged): re-raise a source-volume inspect that failed
    for a reason other than NotFound instead of keeping the mount. The start
    path wants "unknown" to mean "do not recreate"; a caller that REPORTS the
    answer (system apply's `restart_required`) must not present an unknown
    as "matches". The same holds for a shared-folder owner bound that could
    not be read (trinity#5380): kept, or raised under ``strict``.
    """
    config = db.get_shared_folder_config(agent_name)
    if not config:
        # No config - check that no shared mounts exist
        mounts = container.attrs.get("Mounts", [])
        for m in mounts:
            dest = m.get("Destination", "")
            if dest == "/home/developer/shared-out" or dest.startswith("/home/developer/shared-in/"):
                return False  # Has mounts but no config - needs recreation to remove
        return True

    mounts = container.attrs.get("Mounts", [])
    mount_dests = {m.get("Destination") for m in mounts}
    mount_writable = {m.get("Destination"): bool(m.get("RW", True)) for m in mounts}

    # Check expose mount
    if config.expose_enabled:
        if "/home/developer/shared-out" not in mount_dests:
            return False  # Config says expose, but mount missing
    else:
        if "/home/developer/shared-out" in mount_dests:
            return False  # Config says no expose, but mount exists

    # Check consume mounts — in BOTH directions, like the expose branch above
    # (trinity-enterprise#739). The set is computed through `is_permitted`, so a
    # grant withdrawn since the container was built leaves a mount that is
    # present but no longer expected; that is drift, and the start-time
    # recreate drops it. Checking only "expected but missing" let a withdrawn
    # grant's mount survive every restart.
    expected = set()
    if config.consume_enabled:
        try:
            consumed = consumed_shared_folders(agent_name)
        except OwnerBoundUnreadable as e:
            # trinity#5380: the owner bound could not be read, which is not
            # "no longer permitted". Like an unreadable volume below (#2196),
            # an unknown must not read as drift and recreate the container
            # without its folders: keep the shared-in mounts it has, apart from
            # one whose permission or Expose is gone, read on their own below.
            # Everything above already matched. A caller that reports the
            # answer (`strict`) must not present an unknown as "matches".
            if strict:
                raise
            try:
                # Off the loop: the permission and Expose reads (#4674).
                kept = await asyncio.to_thread(lambda: {
                    db.get_shared_mount_path(source)
                    for source, _ in shared_folders_kept_on_unknown(agent_name, mounts)})
            except Exception as read_error:  # noqa: BLE001 — an unknown is not drift
                logger.warning(
                    "[#5380] shared-folder owner bound for %s could not be read (%s: %s), "
                    "nor its permissions (%s: %s); keeping its shared-in mounts as they are",
                    agent_name, type(e.__cause__).__name__, e.__cause__,
                    type(read_error).__name__, read_error,
                )
                return True
            # A mount whose edge or Expose is gone is drift whatever the bound
            # says, so the start (and the sweep's rebuild, which runs through
            # it) still drops it; the rest is kept as it is.
            dropped = sorted(d for d in mount_dests
                             if d and d.startswith(_SHARED_IN_PREFIX) and d not in kept)
            logger.warning(
                "[#5380] shared-folder owner bound for %s could not be read (%s: %s); "
                "keeping the shared-in mounts it still holds the permission to%s",
                agent_name, type(e.__cause__).__name__, e.__cause__,
                f", dropping {dropped}" if dropped else "",
            )
            return not dropped
        for source_agent, mode in consumed:
            mount_path = db.get_shared_mount_path(source_agent)
            # Check if volume exists (async to avoid blocking)
            try:
                await volume_get(await folder_volumes.folder_volume(
                    source_agent, folder_volumes.SHARED, db_ops=db))
            except docker.errors.NotFound:
                continue  # Volume doesn't exist yet, OK to skip
            except Exception:
                # Docker unreadable is not "no volume" (#2196): an unknown
                # answer must not read as drift and recreate a running
                # container, so keep whatever mount is there.
                if strict:
                    raise
                if mount_path in mount_dests:
                    expected.add(mount_path)
                continue
            if mount_path not in mount_dests:
                return False  # Should be mounted but isn't
            # The mode is part of the mount (§9.3 FR-1): a container built under
            # an older rule, or before the consumer owner's authority changed,
            # holds the wrong one and is rebuilt like any other drift.
            if mount_writable[mount_path] != (mode == "rw"):
                return False
            expected.add(mount_path)
    for dest in mount_dests:
        if dest and dest.startswith(_SHARED_IN_PREFIX) and dest not in expected:
            return False  # Mounted but no longer permitted (or consume disabled)

    return True


def check_api_key_env_matches(container, agent_name: str) -> bool:
    """
    Check if container's auth env vars match the current setting.
    Returns True if env matches config, False if recreation needed.

    SUB-002: When a subscription is assigned, CLAUDE_CODE_OAUTH_TOKEN must be
    present with the correct value, and ANTHROPIC_API_KEY must be absent.
    """
    # Get current env vars from container
    env_list = container.attrs.get("Config", {}).get("Env", [])
    env_dict = {e.split("=", 1)[0]: e.split("=", 1)[1] for e in env_list if "=" in e}

    has_api_key = "ANTHROPIC_API_KEY" in env_dict and env_dict["ANTHROPIC_API_KEY"]
    has_oauth_token = "CLAUDE_CODE_OAUTH_TOKEN" in env_dict and env_dict["CLAUDE_CODE_OAUTH_TOKEN"]

    # trinity-enterprise#1597: names the managed model source wrote are drift
    # on any branch but its own; the recreate removes them.
    leftover = model_source_provider.has_leftover(env_dict)

    # Subscription takes priority — if assigned, must have token and NOT have API key
    subscription_id = db.get_agent_subscription_id(agent_name)
    if subscription_id is not None:
        if leftover:
            return False
        if has_api_key:
            return False
        if not has_oauth_token:
            return False
        # Verify token value matches DB
        expected_token = db.get_subscription_token(subscription_id)
        if expected_token and env_dict.get("CLAUDE_CODE_OAUTH_TOKEN") != expected_token:
            return False
        return True

    # The managed model source (inert with no provider; the env is built for
    # Claude Code runtimes only, whichever runtimes the provider offers): exactly the env it asks for, no OAuth token, an empty API key.
    # Without this branch the empty key + use_platform_api_key would read as
    # drift and recreate the agent on every start.
    runtime = (
        env_dict.get("AGENT_RUNTIME")
        or (container.attrs.get("Config", {}).get("Labels") or {}).get("trinity.agent-runtime")
        or "claude-code"
    )
    managed = model_source_provider.agent_env(agent_name, runtime)
    if managed is not None:
        return model_source_provider.env_matches(env_dict, managed)
    if leftover:
        return False

    use_platform_key = db.get_use_platform_api_key(agent_name)
    if use_platform_key:
        # Should have the platform key and NOT have oauth token
        if has_oauth_token:
            return False
        expected_key = get_anthropic_api_key()
        current_key = env_dict.get("ANTHROPIC_API_KEY", "")
        return current_key == expected_key
    else:
        # Should NOT have the key or oauth token
        return not has_api_key and not has_oauth_token


def check_guardrails_env_matches(container, agent_name: str) -> bool:
    """
    GUARD-001: Verify the container's AGENT_GUARDRAILS env var matches the
    per-agent override stored in the database. Returns False when the user
    has updated guardrails via PUT /api/agents/{name}/guardrails but the
    container is still running with stale config — signals that start_agent
    should recreate the container so startup.sh re-renders the runtime JSON.
    """
    import json as _json

    env_list = container.attrs.get("Config", {}).get("Env", [])
    env_dict = {e.split("=", 1)[0]: e.split("=", 1)[1] for e in env_list if "=" in e}
    current = env_dict.get("AGENT_GUARDRAILS", "")

    # ent#926: `visitor_shell` is read live by the backend on every turn, so a
    # change to it alone must not recreate the container.
    # trinity-enterprise#341: `tool_access` records the owner's profile choice;
    # what it enforces is already in `disallowed_tools` and the read-only layer
    # (live), so a change to the record alone must not recreate the container.
    # trinity-enterprise#1512: `run_limits_declared` records what a template or
    # manifest wrote; the limits themselves are the keys beside it.
    # trinity-enterprise#1318: `primary_reach` is read live per turn too.
    live = {"visitor_shell", "tool_access", "run_limits_declared", "primary_reach"}
    # trinity-enterprise#1597: compared with what the build writes — the stored
    # list plus a managed source's denied tools — so those are never drift.
    labels = container.attrs.get("Config", {}).get("Labels") or {}
    stored_config = model_source_provider.container_guardrails(
        agent_name, env_dict.get("AGENT_RUNTIME") or labels.get("trinity.agent-runtime"),
        db.get_guardrails_config(agent_name)) or {}
    desired = {k: v for k, v in stored_config.items() if k not in live}

    if not desired and not current:
        return True
    try:
        running = _json.loads(current or "{}")
        # trinity-enterprise#1637: the allowed commands are compared on their
        # own. A save writes them into the running container, so a list the
        # container was not created with is drift only when that write did not
        # happen in THIS container (a save while stopped, a write that failed).
        from services import command_allow_list_service as allow_list
        if not allow_list.container_holds(stored_config, running, container):
            return False
        # trinity-enterprise#1636: the same for what the owner keeps for themselves.
        from services import denied_access_service as kept
        if not kept.container_holds(stored_config, running, container):
            return False
        own = {allow_list.acl.CONFIG_KEY, kept.rules.CONFIG_KEY}
        desired = {k: v for k, v in desired.items() if k not in own}
        if isinstance(running, dict):
            running = {k: v for k, v in running.items() if k not in live and k not in own}
        return running == desired
    except (_json.JSONDecodeError, ValueError):
        return False


def check_pull_mode_env_matches(container, agent_name: str) -> bool:
    """#3590: the container's ``TRINITY_PULL_MODE`` flag agrees with the
    ``PULL_MODE_PILOT_AGENTS`` allowlist. ``False`` signals ``start_agent``
    to recreate — a pilot running a pre-flag container (the allowlist was
    edited after create, or the container was rebuilt by a path that forgot
    the opt-in) runs no pull worker while the backend routes its work to the
    durable queue; a de-piloted agent still carrying the flag keeps pulling.
    Canary B-08 reports both states as ``workers_missing`` and used to send
    the operator to a manual recreate.

    Flag only — the pool size (``TRINITY_MAX_PARALLEL_TASKS``) is NOT compared:
    a changed parallel limit is #3039's live resize, not a recreate on every
    start. Fail-safe: unreadable attrs match, never a 500 on the start path.
    """
    from services.pull_pilot import is_pull_pilot_agent

    try:
        attrs = container.attrs
        if not attrs:
            return True  # not observed — never a drift verdict on a blind read
        env_list = attrs.get("Config", {}).get("Env", []) or []
        env_dict = {e.split("=", 1)[0]: e.split("=", 1)[1] for e in env_list if "=" in e}
    except Exception:  # noqa: BLE001 — attrs absent or shaped differently
        return True
    baked = env_dict.get("TRINITY_PULL_MODE", "").strip().lower() == "true"
    piloted = bool(is_pull_pilot_agent(agent_name))
    if baked != piloted:
        return False
    # #3814: a piloted system agent also needs the URL its worker polls with
    # (regular agents always carry it). Without it the pool never starts.
    if piloted and is_system_agent_name(agent_name):
        return bool(env_dict.get("TRINITY_BACKEND_URL"))
    return True


def check_agent_auth_token_env_matches(container, agent_name: str) -> bool:
    """#1159: verify the container's ``TRINITY_AGENT_AUTH_TOKEN`` matches the
    token derived for the agent's CURRENT name. Returns ``True`` if it matches,
    ``False`` (→ recreate) when the env is missing or stale.

    Catches two cases:
      * old-image / pre-#1159 container with no token → recreate injects it;
      * a renamed container still carrying ``derive(old_name)`` → recreate
        re-derives under the new name so it stops 401-ing once enforcement is on.

    Deterministic derive means the value this checks is exactly what the
    create/recreate inject writes, so the recreate converges in a single pass
    (no infinite recreate loop — same contract as the guardrails/PAT matchers).
    """
    env_list = container.attrs.get("Config", {}).get("Env", [])
    env_dict = {e.split("=", 1)[0]: e.split("=", 1)[1] for e in env_list if "=" in e}
    return env_dict.get("TRINITY_AGENT_AUTH_TOKEN") == derive_agent_token(agent_name)


def check_agent_name_env_matches(container, agent_name: str) -> bool:
    """#3813: the container's ``AGENT_NAME`` env and ``trinity.agent-name``
    label name the agent's CURRENT name. ``False`` (→ recreate) when either is
    present and different.

    Rename moves only the Docker container name. The first start after it
    recreates via the token predicate above, and that recreate now re-bakes the
    name too. This predicate repairs agents that went through that recreate
    before it did: token current, name stale, so nothing else fires. The agent
    server reads ``AGENT_NAME`` for ``/health``, the heartbeat, pull worker ids,
    the result callback and git auto-sync, all of which 403 under the old name.

    Absent values match: every create site bakes both, and an absent value is
    never a drift verdict (same rule as ``check_pull_mode_env_matches``).
    Unreadable attrs match, never a 500 on the start path.
    """
    try:
        config = container.attrs.get("Config", {}) or {}
        env_list = config.get("Env", []) or []
        env_dict = {e.split("=", 1)[0]: e.split("=", 1)[1] for e in env_list if "=" in e}
        label = (config.get("Labels") or {}).get("trinity.agent-name")
    except Exception:  # noqa: BLE001 — attrs absent or shaped differently
        return True
    env_name = env_dict.get("AGENT_NAME")
    return (env_name is None or env_name == agent_name) and (label is None or label == agent_name)


def check_opencode_provider_env_matches(container) -> bool:
    """trinity-enterprise#1388: an OpenCode container carries the platform's
    current OpenRouter key and default provider address, and (trinity-enterprise#1385)
    the owner's own provider address. ``False`` (→ recreate)
    when any differs from what ``apply_opencode_provider_env`` would write
    now, a removed setting included.

    The two names reach a container only when it is created or recreated, so
    without this a stop and start after a save brought the old values back.
    Any other runtime matches: its env never carries these names. Unreadable
    attrs or settings match, never a 500 on the start path.
    """
    try:
        config = container.attrs.get("Config", {}) or {}
        env_list = config.get("Env", []) or []
        env_dict = {e.split("=", 1)[0]: e.split("=", 1)[1] for e in env_list if "=" in e}
        runtime = env_dict.get("AGENT_RUNTIME") or (config.get("Labels") or {}).get("trinity.agent-runtime")
        if (runtime or "").strip().lower() != "opencode":
            return True
        # Imported here: tests that load this module beside a stand-in settings
        # module must not need the two names.
        from services.settings_service import OPENCODE_PROVIDER_ENV_KEYS, get_opencode_provider_env
        expected = get_opencode_provider_env()
        # trinity-enterprise#1385: the owner's own provider address too, so a
        # saved or cleared one reaches the agent on its next cold start.
        from services import agent_opencode_provider_service
        agent_name = (config.get("Labels") or {}).get("trinity.agent-name") or env_dict.get("AGENT_NAME")
        # On a managed model source the seam owns the provider and the setting
        # is not written (`apply_opencode_provider_env`), so it cannot differ.
        from services import model_source_provider
        own_matches = model_source_provider.has_leftover(env_dict) or \
            agent_opencode_provider_service.container_env_matches(env_dict, agent_name)
    except Exception:  # noqa: BLE001 — attrs absent or shaped differently, settings unreadable
        return True
    return own_matches and all(env_dict.get(key) == expected.get(key) for key in OPENCODE_PROVIDER_ENV_KEYS)


def check_agent_mcp_key_matches(container, agent_name: str) -> bool:
    """#1854: verify the container is configured with a LIVE agent-scoped MCP key.

    Returns ``True`` if it matches, ``False`` (→ recreate) when the container
    either cannot inject at all or is carrying a key the platform no longer
    recognizes. The self-heal half of #1854.

    Drift when:
      * ``TRINITY_MCP_API_KEY`` **or** ``TRINITY_MCP_URL`` is absent — the agent
        server's ``inject_trinity_mcp_if_configured`` early-returns unless BOTH
        are set, so a hand-written or stale ``trinity`` entry in ``.mcp.json`` is
        never overwritten, on any start, forever. The creation-time mint is
        ``try/except``-swallowed and sets the two together, so a failed mint
        produces exactly this state permanently; or
      * ``sha256(env value)`` matches no **active** ``scope='agent'`` row for
        this agent — the key was rotated, revoked, or belongs to somebody else.

    The env plaintext is hashed and discarded. It is NEVER logged.

    ``trinity-system`` (#4239) is checked against its own ``scope='system'``
    row bound to its name, never against ``scope='agent'``. Its repair is
    ``agent_mcp_key_service.rebake_system_agent_key``, which mints a system-
    scoped key; the generic heal refuses it (an agent-scoped replacement is an
    irreversible privilege downgrade, #1816). A running system agent is never
    recreated, so a ``False`` here repairs on its next cold start only.

    Exemption, structural: ephemeral ghosts — volume-less by design ("ghosts
    never recreate"), so a recreate silently destroys the workspace mid-budget,
    including ``~/.trinity/pending-results/`` (trinity-enterprise#69, #1083).

    Loop safety: a successful mint satisfies this predicate on the next
    evaluation (the recreate bakes the value this function hashes), so it
    converges in a single pass — the same contract as the guardrails/PAT/auth-
    token matchers. A *failed* mint leaves it unsatisfied, but
    ``start_agent_internal`` runs on an explicit start, never on a timer, so the
    worst case is one extra recreate per manual start — bounded, not hot.

    Fail-SAFE on any error: a transient DB blip must not turn every start in the
    fleet into a container recreate, so an exception reads as "no drift".
    """
    try:
        system = is_system_agent_name(agent_name)
        if not system:
            try:
                eph = db.get_agent_ephemeral_info(agent_name)
            except Exception:
                return True
            if isinstance(eph, dict) and eph.get("is_ephemeral"):
                return True

        env_list = container.attrs.get("Config", {}).get("Env", [])
        env_dict = {e.split("=", 1)[0]: e.split("=", 1)[1] for e in env_list if "=" in e}
        env_key = env_dict.get("TRINITY_MCP_API_KEY")
        env_url = env_dict.get("TRINITY_MCP_URL")
        if not env_key or not env_url:
            return False

        from db.mcp_keys import hash_mcp_api_key

        row = db.find_mcp_key_by_hash(hash_mcp_api_key(env_key))
        return bool(
            row
            and row.get("is_active")
            and row.get("scope") == ("system" if system else "agent")
            and row.get("agent_name") == agent_name
        )
    except Exception as e:  # noqa: BLE001 — never churn the fleet on an error
        logger.warning(
            "check_agent_mcp_key_matches failed for %s (%s: %s) — treating as no drift",
            agent_name, type(e).__name__, e,
        )
        return True


def needs_per_agent_pat_injection(agent_name: str) -> bool:
    """#1264: True when the agent has a **per-agent** GitHub PAT configured AND
    git sync — i.e. the container SHOULD carry that token.

    Gated on ``db.get_agent_github_pat`` (the per-agent PAT only), NOT
    ``get_github_pat_for_agent`` (which falls back to the global platform PAT).
    Using the global fallback here would force-recreate / inject into every
    tokenless git agent the moment an operator sets a global PAT — that's #211's
    deliberate opt-in `.env` path, not this one's job, and is out of #1264 scope.

    Shared by the recreate matcher (:func:`check_github_pat_env_matches`) and the
    lifecycle recreate inject gate so the two predicates cannot drift — if they
    did, the matcher could keep requesting a recreate the inject never satisfies
    (infinite recreate loop).
    """
    return bool(db.get_agent_github_pat(agent_name)) and bool(db.get_git_config(agent_name))


def check_github_pat_env_matches(
    container, agent_name: str, coverage: Optional[bool] = False
) -> bool:
    """
    Check if container's GITHUB_PAT env var matches the effective PAT for this agent.
    Returns True if env matches (or agent has no PAT), False if recreation needed.
    Checks per-agent PAT first, then falls back to platform PAT.
    """
    from routers.git import get_github_pat_for_agent
    from services.github_token_provider import BROKER_ENV, wants_broker
    from services.agent_service.lifecycle import _app_working_branch

    env_list = container.attrs.get("Config", {}).get("Env", [])
    env_dict = {e.split("=", 1)[0]: e.split("=", 1)[1] for e in env_list if "=" in e}

    container_pat = env_dict.get("GITHUB_PAT")
    # trinity-enterprise#1278: `coverage` is the repo-token provider's answer
    # for this agent's repo (True, False, None for unknown). A broker-mode
    # container holds no PAT, so there is nothing to compare; it needs a
    # recreate only when the mode itself should change. `wants_broker` is the
    # same function the recreate env writer uses.
    carried_flag = env_dict.get(BROKER_ENV) == "1"
    if carried_flag or coverage:
        want = wants_broker(
            coverage=coverage,
            carried_flag=carried_flag,
            would_bake_pat=bool(container_pat),
            has_own_pat=bool(db.get_agent_github_pat(agent_name)),
            # trinity-enterprise#1279: the same input the env writer passes.
            no_pat_configured=not get_github_pat_for_agent(agent_name)
            or _app_working_branch(db.get_git_config(agent_name)),
        )
        if want != carried_flag:
            return False
        if want:
            return True
    if not container_pat:
        # #1264: a tokenless container needs a recreate ONLY when a per-agent PAT
        # is configured (so creation/recreate will inject it). A global-only PAT
        # must NOT force tokenless agents to recreate — see
        # needs_per_agent_pat_injection. Recreate converges in one pass because
        # the lifecycle inject gate uses the SAME predicate.
        return not needs_per_agent_pat_injection(agent_name)

    # Container already has a token — keep it in sync with the effective PAT
    # (per-agent first, then the global fallback for already-tokened containers).
    current_pat = get_github_pat_for_agent(agent_name)
    if not current_pat:
        # No PAT configured anywhere — can't update, leave as-is
        return True

    return container_pat == current_pat


def check_resource_limits_match(container, agent_name: str) -> bool:
    """
    Check if container's resource limits match the current database settings.
    Returns True if resources match, False if recreation needed.
    """
    # Get DB settings (may be None if using template defaults)
    db_limits = db.get_resource_limits(agent_name)

    # Get current container limits from labels (stored during creation)
    labels = container.attrs.get("Config", {}).get("Labels", {})
    current_memory = labels.get("trinity.memory", "4g")
    current_cpu = labels.get("trinity.cpu", "2")

    if db_limits is None:
        # No custom limits set in DB - container should use template defaults
        # Don't trigger recreation just because DB is empty
        return True

    # Compare DB limits with current container limits
    expected_memory = db_limits.get("memory") or current_memory
    expected_cpu = db_limits.get("cpu") or current_cpu

    if expected_memory != current_memory:
        logger.info(f"Resource mismatch for {agent_name}: memory {current_memory} -> {expected_memory}")
        return False

    if expected_cpu != current_cpu:
        logger.info(f"Resource mismatch for {agent_name}: cpu {current_cpu} -> {expected_cpu}")
        return False

    return True


def check_full_capabilities_match(container, agent_name: str) -> bool:
    """
    Check if container's full_capabilities setting matches the current system-wide setting.
    Returns True if capabilities match, False if recreation needed.

    When full_capabilities=True:
    - Container runs with Docker default capabilities
    - Can install packages with apt-get, use sudo

    When full_capabilities=False:
    - Container runs with restricted capabilities
    - More secure but cannot install packages

    Note: This is now a system-wide setting, not per-agent.
    """
    # #1816: the system agent runs FULL_CAPABILITIES by CONTRACT (package
    # installation — see system_agent_service._create_system_agent), not by the
    # admin-settable fleet default this predicate otherwise compares against.
    #
    # The exemption is what makes creation's `trinity.full-capabilities: 'true'`
    # label safe. That label is required by the #1816 convergence invariant (a
    # missing label reads as `false` and leaves this predicate PERMANENTLY
    # mismatched, and because a config recreate resolves the image from a tag,
    # a permanent mismatch is also a permanent image-adoption trigger). But
    # pinning the label ALONE would, on any install with
    # `agent_full_capabilities=false`, produce a mismatch that can never
    # converge: recreate on every start, forever — exactly the hazard this
    # module documents for the guardrails/PAT matchers.
    #
    # `recreate_container_with_updated_config`'s `full_capabilities` override is
    # the writer half of the same contract; both route through
    # `is_system_agent_name` so writer and checker cannot disagree.
    if is_system_agent_name(agent_name):
        return True

    # Get system-wide setting
    system_full_caps = get_agent_full_capabilities()

    # Get current container setting from labels
    labels = container.attrs.get("Config", {}).get("Labels", {})
    current_full_caps = labels.get("trinity.full-capabilities", "false").lower() == "true"

    if system_full_caps != current_full_caps:
        logger.info(f"Capabilities mismatch for {agent_name}: container={current_full_caps} -> system={system_full_caps}")
        return False

    return True


async def check_base_image_state(
    container, agent_name: str
) -> Literal["match", "drift", "unknown"]:
    """#1809 core / #1816 3-state: does the container still run the image its
    own tag resolves to?

    * ``"match"`` — the reference resolves to the id the container runs.
    * ``"drift"`` — the base image was rebuilt underneath the container.
    * ``"unknown"`` — the check could not run (unreadable attrs, unresolvable
      reference, Docker error). Never silent: every ``unknown`` exit logs a
      WARNING, because a permanently unreadable check would otherwise be
      indistinguishable from "no drift" — the #1809 symptom itself. A detected
      drift logs the old→new ids.

    #1816 split this out of :func:`check_base_image_matches` so a caller that
    *reports* drift rather than acting on it — the system-agent bootstrap's
    read-only running branch and its staleness alarm — can tell "the image is
    current" from "the check failed". An alarm built on a boolean that
    conflates the two would recreate the #1809 symptom one layer up. The
    recreate path still consumes only the boolean wrapper below, so its
    behaviour is unchanged.

    The comparison is against the container's OWN ``Config.Image`` reference,
    so a version-pinned container (``trinity-agent-base:0.8.0``) drifts only
    when that specific tag is re-pointed, and an ID/digest-pinned container
    compares its ID to itself — a deliberate, documented no-op.

    Unlike the sibling predicates this one does a live Docker round-trip, so it
    is async via ``docker_utils.image_get`` (event-loop safety) and callers
    evaluate it lazily — only when no other predicate already forced a
    recreate.
    """
    attrs = getattr(container, "attrs", None) or {}
    running_image_id = attrs.get("Image")
    image_ref = (attrs.get("Config") or {}).get("Image")
    if not running_image_id or not image_ref:
        logger.warning(
            f"Base-image check for {agent_name}: container attrs carry no image "
            f"id/reference — skipping image-drift evaluation (fail-open)"
        )
        return "unknown"
    try:
        current_id = (await image_get(image_ref)).id
    except docker.errors.ImageNotFound:
        logger.warning(
            f"Base-image check for {agent_name}: image reference '{image_ref}' "
            f"no longer resolves — skipping image-drift evaluation (fail-open; "
            f"a recreate would fail on the same missing reference)"
        )
        return "unknown"
    except Exception as e:
        logger.warning(
            f"Base-image check for {agent_name} failed ({type(e).__name__}: {e}) "
            f"— skipping image-drift evaluation (fail-open)"
        )
        return "unknown"
    if current_id != running_image_id:
        logger.info(
            f"Base image drift for {agent_name}: {running_image_id} -> "
            f"{current_id} (reference '{image_ref}')"
        )
        return "drift"
    return "match"


async def check_base_image_matches(container, agent_name: str) -> bool:
    """#1809: does the container still run the image its own tag resolves to?

    Returns True (match — no recreate needed) or False (the base image was
    rebuilt underneath the container). FAIL-OPEN: any unreadable state returns
    True, because a false mismatch would recreate the whole fleet — and on
    ``ImageNotFound`` a recreate would fail on the same missing reference
    anyway.

    Thin wrapper over the #1816 3-state :func:`check_base_image_state` — only
    ``"drift"`` is actionable, so ``"match"`` and ``"unknown"`` both return
    True, reproducing this function's pre-#1816 behaviour exactly. One
    comparison, one place: no caller may hand-roll an image-id compare.
    """
    return await check_base_image_state(container, agent_name) != "drift"
