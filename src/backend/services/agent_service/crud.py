"""
Agent Service CRUD - Agent creation and deletion operations.

Contains the core logic for creating and deleting agents.
"""
import asyncio
import io
import os
import re
import json
import secrets
import docker
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Union

import yaml
from fastapi import HTTPException, Request

from models import AgentConfig, AgentCreateStatus, AgentStatus, User
from db_models import ScheduleCreate
from database import db
from db.permissions import OwnerBoundUnreadable
from services import docker_service
from services.docker_service import (
    get_agent_by_name,
    get_agent_container,
    get_next_available_port,
    get_agent_status_from_container,
)
from services.docker_utils import (
    volume_get, volume_create, containers_run, container_remove,
    agent_volume_labels
)
from services.agent_runtime_state import clear_agent_breakers, clear_agent_runtime_state
from services import template_service
from services.template_service import (
    CredentialDeclarationError,
    credential_mcp_server_names,
    fetch_template_metadata_result_for_create,
    get_github_template,
    is_catalog_github_template,
    metadata_reason_is_unreadable,
    _sanitize_for_warning,
    generate_credential_files,
)
from services.template_schedules import normalize_declared_schedules
from services.template_plugins import normalize_declared_plugins
from services.template_skills import normalize_declared_library_skills
from services import metric_registry
from services import agent_model_seed
from services import agent_runtime_record
from services import git_service
from services import github_token_provider
from services import model_source_provider  # trinity-enterprise#1597
from services.settings_service import apply_opencode_provider_env, get_anthropic_api_key, resolve_github_pat, resolve_github_pat_candidates, get_agent_full_capabilities, get_agent_quota_for_role, get_agent_default_resources, get_agent_default_require_email, get_ephemeral_agent_quota, get_ephemeral_ttl_ceiling_seconds
from services.entitlement_service import entitlement_service
from services import rate_limiter
from services import template_source_policy
from . import ephemeral as ephemeral_service
from services.github_service import GitHubService, GitHubError, github_error_words
from services.agent_auth import derive_agent_token
from utils.helpers import parse_iso_timestamp, sanitize_agent_name, to_utc_iso, utc_now_iso
from utils.safe_yaml import HardenedYamlError, load_template_yaml
from utils import run_limits as run_limits_policy  # trinity-enterprise#1512
from utils import avatar_paths
from utils.log_masking import masked_traceback
from .fork_to_own import (
    SAVED_TOKEN_TIERS, fork_pat_required, fork_template_to_own_repo, saved_token_message,
    saved_token_needs_a_session,
)
from . import snapshot_import
from . import custom_instructions  # #4890
from . import folder_volumes  # #1669
from .helpers import validate_base_image, is_claude_runtime, validate_runtime, validate_runtime_model, consumed_shared_folders
from utils.template_runtime import template_runtime
from services import runtime_catalog
from .lifecycle import RESTRICTED_CAPABILITIES, FULL_CAPABILITIES
from .capabilities import (
    AGENT_TMPFS_MOUNT,
    AGENT_DEFAULT_TMPDIR,
    AGENT_LOG_CONFIG,
    AGENT_RESTART_POLICY,
    normalize_cpu,
    normalize_memory,
    VALID_MEMORY,
)
from services.agent_ssh_binding import (
    AgentSshBindAddressError,
    agent_ssh_port_binding,
    raise_for_ssh_bind_failure,
)

logger = logging.getLogger(__name__)

# Allowed chars in a `local:`-prefixed template name. Strict enough to
# block path traversal (`..`, `/`, `\`, leading dots) so the templates
# directory join in `create_agent_internal` can't escape into arbitrary
# filesystem reads (CodeQL py/path-injection on #950 PR).
_LOCAL_TEMPLATE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*\Z")

# Allowed chars in a template-declared credential-file path. Unlike
# `_LOCAL_TEMPLATE_NAME_RE` this is a *relative path*, so `/` is permitted —
# but nothing that could start an absolute path or a traversal.
# (trinity-enterprise#128)
_CRED_FILE_PATH_RE = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._/-]*$")

_CONTAINER_CURATED_TEMPLATES = Path("/agent-configs/templates")


def _repo_local_templates_dir() -> Path:
    """Repo-relative curated-template directory, for source-run backends.

    Mirrors the fallback in `template_service._local_templates_dir()` (#843).
    It is **hand-rolled, never imported**: `services.template_service` is
    MagicMocked by the #1484 characterization harness, so a gate that called
    into it would be satisfied by a truthy mock and those tests would stay
    green on the pre-#1759 behaviour — a silent, uncatchable regression.

    `parents[4]`, NOT `.parent * 4`: this module lives one directory deeper
    than `template_service.py` (`services/agent_service/` vs `services/`), so
    the copy-pasted four-`.parent` form yields
    `<repo>/src/config/agent-templates`, which does not exist. Pinned by
    `tests/unit/test_1759_template_root_parity.py`.
    """
    # The guard is NOT decorative. In the container layout
    # `/app/services/agent_service/crud.py` has only 4 parents (0-3), so a bare
    # `parents[4]` raises IndexError — and `_LOCAL_TEMPLATE_ROOTS` is computed at
    # IMPORT time, so that IndexError would stop the backend booting rather than
    # degrade a single request. The branch is believed unreachable (taken only
    # when `/agent-configs/templates` is absent, and both compose files always
    # bind it on `backend`), but "believed unreachable" is not a reason to ship a
    # crash-on-import path — especially one this file introduces.
    parents = Path(__file__).resolve().parents
    if len(parents) <= 4:
        # No repo root above us: an installed/container layout, where the
        # container catalog is the only meaningful answer.
        return _CONTAINER_CURATED_TEMPLATES
    return parents[4] / "config" / "agent-templates"


def _curated_templates_root() -> Path:
    """Curated-catalog root: the read-only bind mount inside a Trinity
    container, the in-repo catalog otherwise (#1759).

    Without the fallback neither root exists outside a container, so the
    `UNKNOWN_LOCAL_TEMPLATE` gate below (#1793) would 404 *every* `local:`
    create in dev shells, source-run CI and unit tests — the gate would be
    hostile exactly where the test suite runs, and #1793 could only paper over
    that by pointing `_LOCAL_TEMPLATE_ROOTS` at a tmp fixture inside the #1484
    harness (the #1638 accidental-green pattern).
    """
    if _CONTAINER_CURATED_TEMPLATES.exists():
        return _CONTAINER_CURATED_TEMPLATES.resolve()
    return _repo_local_templates_dir()


def _default_host_templates_base() -> str:
    """Fallback bind-source base for the `/template` mount (#1759).

    Inside a Trinity container the catalog is the read-only bind at
    `/agent-configs/templates` and compose always sets `HOST_TEMPLATES_PATH`,
    so this returns today's literal relative default verbatim — the container
    path is byte-identical. Outside a container the repo path *is* a host path
    and a valid bind source, so return it resolved rather than a relative path
    Docker would refuse.
    """
    if _CONTAINER_CURATED_TEMPLATES.exists():
        return "./config/agent-templates"
    return str(_repo_local_templates_dir())


# Roots that a resolved local-template path must stay within (#950). Read at
# THREE seams — `_resolve_local_template`, the `/template` bind decision in
# `_stage_config_files`, and (since #1900) the credential-file stager in the
# same function — which must always agree (#1759). The first two were named by
# #1759; the third existed all along and did NOT agree, because it re-derived
# the directory from the template's untrusted `name:` field. Two of the three
# now share `_resolve_local_template_dir`, which is what makes the agreement
# structural rather than a convention. Kept a module-level tuple: it is the
# single monkeypatch point the create tests use.
_LOCAL_TEMPLATE_ROOTS = (
    _curated_templates_root(),
    Path("/data/deployed-templates").resolve(),
)


def _safe_local_template_path(template_name: str, root: Path) -> Path:
    """Join `template_name` onto `root` and prove it didn't traverse out.

    Two-step defense:

    1. Regex allowlist on the name (rejects `..`, `/`, `\\`, leading
       dots etc.) — fail fast with HTTP 400 for obviously hostile input.
    2. Resolve the joined path and assert `is_relative_to(root)` — this
       is the pattern CodeQL recognises as a `py/path-injection`
       barrier, so the static analyser stops marking subsequent
       `.exists()` / `open()` calls on the returned path as tainted.

    Either failure raises `HTTPException(400)` with structured code
    `INVALID_LOCAL_TEMPLATE_NAME`.
    """
    if (
        not template_name
        or ".." in template_name
        or not _LOCAL_TEMPLATE_NAME_RE.match(template_name)
    ):
        raise HTTPException(
            status_code=400,
            detail={
                "error": (
                    f"Invalid local template name {template_name!r}: must match "
                    f"[a-zA-Z0-9][a-zA-Z0-9_.-]* with no '..' segments."
                ),
                "code": "INVALID_LOCAL_TEMPLATE_NAME",
            },
        )
    candidate = (root / template_name).resolve()
    if not candidate.is_relative_to(root):
        raise HTTPException(
            status_code=400,
            detail={
                "error": (
                    f"Resolved template path {candidate} escaped expected root {root}."
                ),
                "code": "INVALID_LOCAL_TEMPLATE_NAME",
            },
        )
    return candidate


def _safe_cred_file_path(relative_path: str, root: Path) -> Path:
    """Join a template-declared credential-file path onto `root`, proving it stays inside.

    `credentials.config_files[].path` is an author-controlled string that ends
    up as `open(root / path, "w")`, and a template is untrusted input — any
    authenticated user can upload one through `deploy_local_agent_logic`. An
    absolute path silently wins the join (`Path("/a") / "/etc/x"` is `/etc/x`)
    and `..` walks out of it, so without this the declaration is an
    arbitrary-file-write primitive. (trinity-enterprise#128)

    `template_service.credential_shape_errors` already rejects both shapes at
    the parse boundary; this is the barrier at the sink. Two steps, mirroring
    `_safe_local_template_path`:

    1. Allowlist the raw string — reject empty, absolute, `..`-bearing and
       anything outside `[A-Za-z0-9._/-]`, BEFORE it reaches the join.
    2. Resolve the joined path and assert `is_relative_to(root)`.

    Step 1 is not redundant: it is what makes the guard legible to a reader
    *and* to CodeQL, which does not treat resolve + `is_relative_to` alone as a
    `py/path-injection` barrier (this helper was flagged high-severity twice
    when it had only step 2).

    Raises `HTTPException(400)` with code `INVALID_CREDENTIAL_FILE_PATH`.
    """
    if (
        not relative_path
        or relative_path.startswith("/")
        or ".." in relative_path
        or not _CRED_FILE_PATH_RE.match(relative_path)
    ):
        raise HTTPException(
            status_code=400,
            detail={
                "error": (
                    f"Template credential file path {relative_path!r} is not a "
                    f"plain relative path inside the agent's credential "
                    f"directory."
                ),
                "code": "INVALID_CREDENTIAL_FILE_PATH",
            },
        )

    root = root.resolve()
    candidate = (root / relative_path).resolve()
    if not candidate.is_relative_to(root):
        raise HTTPException(
            status_code=400,
            detail={
                "error": (
                    f"Template credential file path {relative_path!r} escapes "
                    f"the agent's credential directory."
                ),
                "code": "INVALID_CREDENTIAL_FILE_PATH",
            },
        )
    return candidate


#: Where `_stage_config_files` writes an agent's config, its credentials file
#: and its template-generated credential files before they are bind-mounted.
#: Read at call time, so a test can point it at a temporary directory.
_STAGING_ROOT = "/tmp"


def _staging_path(filename: str) -> Path:
    """`_STAGING_ROOT/<filename>`, proven to stay inside the staging root.

    Every staging file name embeds the agent name, which is caller input and is
    only sanitized when the caller does not pass `skip_name_sanitization`. The
    barrier is the shape CodeQL's `py/path-injection` query recognises: the base
    is normalised and given a trailing separator (so a sibling sharing its
    prefix is outside it), the joined path is normalised and must start with it.
    A NUL byte survives both, so it is refused by name.

    A staging name is one path component (`agent-<name>` plus a separator-free
    suffix), so a separator in it is refused too: `agent-x/../agent-victim-creds`
    normalises to agent `victim`'s own staging directory, which is inside the
    root, so containment alone would let one agent's name overwrite another's
    files. No legitimate agent name carries one: `sanitize_agent_name` maps it
    away, and Docker refuses it in the `agent-<name>` container name.

    Raises `HTTPException(400)` with code `INVALID_AGENT_NAME`.
    """
    refusal = HTTPException(
        status_code=400,
        detail={
            "error": (
                "The agent name is not a plain name: it must be a single path "
                "component, with no path separator or NUL byte."
            ),
            "code": "INVALID_AGENT_NAME",
        },
    )
    if "\x00" in filename:
        raise refusal
    if os.sep in filename or (os.altsep and os.altsep in filename):
        raise refusal
    base = os.path.join(os.path.normpath(str(_STAGING_ROOT)), "")
    fullpath = os.path.normpath(os.path.join(base, filename))
    if not fullpath.startswith(base):
        raise refusal
    return Path(fullpath)


def _fork_destination_in_use_message(destination: str, bound_agent: str, username: str) -> str:
    """409 detail for a destination repo already bound to an agent (#93).

    Names the bound agent only when the caller can access it — a creator-role
    caller must not be able to map repo→agent bindings fleet-wide (#186
    enumeration discipline).
    """
    try:
        can_see = db.can_user_access_agent(username, bound_agent)
    except Exception:
        can_see = False
    who = f"agent '{bound_agent}'" if can_see else "another agent"
    return (
        f"Repository '{destination}' is already the workspace of {who}. "
        f"Each agent needs its own repository."
    )


def _get_default_resource(key: str) -> str:
    """Return system-default cpu or memory, falling back to hardcoded safe value."""
    defaults = get_agent_default_resources()
    return defaults.get(key, "2" if key == "cpu" else "4g")


def get_platform_version() -> str:
    """Get the current Trinity platform version from VERSION file."""
    version_paths = [
        Path("/app/VERSION"),  # In container
        Path(__file__).parent.parent.parent.parent.parent / "VERSION",  # Development
    ]
    for version_path in version_paths:
        if version_path.exists():
            return version_path.read_text().strip()
    return "unknown"


# ===========================================================================
# create_agent_internal phase-helpers (#1484)
#
# `create_agent_internal` was decomposed into the named phase-helpers below.
# The orchestrator keeps the `if docker_client: try/except/else` INLINE (so
# *what* is caught is byte-identical) and threads shared builders (`env_vars`,
# `volumes`) and the mutated `config` explicitly; each producing phase RETURNS
# its handles into the orchestrator's local variables. The except/else read the
# single `_RollbackHandles` object, populated ONLY by the orchestrator.
#
# These helpers deliberately stay in this file for now; splitting them into
# `agent_service/creation_phases.py` is the mechanical #1028 follow-up.
# ===========================================================================


@dataclass
class _TemplateResolution:
    """Set-once outputs of the template-resolution phase (github | local).

    Mirrors the upfront `x = None` init block the monolith carried, so a raise
    before a field is produced leaves a benign default (no new NameError
    surface).
    """
    template_data: dict = field(default_factory=dict)
    github_template_path: Optional[str] = None
    github_repo_for_agent: Optional[str] = None
    github_pat_for_agent: Optional[str] = None
    github_pat_tier: str = "none"  # ent#162: per_user/fork → persist per-agent PAT
    # trinity-enterprise#1278: bake the token-broker flag where the platform
    # PAT would have been baked.
    git_token_broker: bool = False
    git_instance_id: Optional[str] = None
    git_working_branch: Optional[str] = None
    fork_upstream_repo: Optional[str] = None
    # trinity-enterprise#705: how the git mode was decided, surfaced in the log
    # (and on the create response) so "why is this agent pull-only?" is answerable.
    git_mode_decision: Optional[dict] = None
    template_shared_folders: Optional[dict] = None
    # trinity-enterprise#89: NORMALIZED declared `schedules:`, fed by BOTH
    # resolver branches. Deliberately NOT folded into `template_data`, which
    # carries two different shapes: raw template YAML on the `local:` path and
    # `{}` on the `github:` path (which has never populated it — hence #383's
    # `persistent_state` and #1169's `data_paths` being silently `local:`-only).
    # `_stage_config_files` gates credential-file generation on
    # `if template_data:`, and the `github:` catalog dict has no `credentials`
    # key at all, so merging the two would change credential generation for
    # every GitHub agent. One normalized carrier, two producers.
    declared_schedules: list = field(default_factory=list)
    # #1704: NORMALIZED declared `plugins:` (Claude Code marketplace plugins),
    # fed by ALL THREE resolver branches — same one-carrier-two-producers shape
    # as `declared_schedules`, NOT folded into `template_data` (the `github:`
    # path never populates it). Empty dict = opt-in no-op.
    declared_plugins: dict = field(default_factory=dict)
    # ent#477: NORMALIZED declared `metrics:`, fed by ALL THREE resolver
    # branches — the same one-carrier-many-producers shape as
    # `declared_schedules` / `declared_plugins`, and NOT folded into
    # `template_data` for the same reason (the `github:` path never populates
    # it). Empty list = this agent declares no metrics, which is a legitimate
    # reconcile, not a no-op: a template that DROPPED its block retires the
    # rows it used to declare.
    declared_metrics: list = field(default_factory=list)
    # §21.3.4: NORMALIZED declared `library_skills:` (skills-library names to
    # assign at creation), fed by ALL THREE resolver branches — the same
    # one-carrier shape as `declared_plugins`, for the same reason. Empty = none.
    declared_library_skills: list = field(default_factory=list)
    # #4442: the model the template declares (`runtime.model`, else a top-level
    # `model:`), fed by both resolver branches. Seeds the agent's own model
    # (`default_model`) at registration. Before #4442 nothing did on the
    # `github:` path, so its agents' wakes ran on the platform default; since
    # #4723 that path also gives the container the same model.
    declared_model: Optional[str] = None
    # trinity-enterprise#1512: the template's `run_limits:` (validated, named
    # 400 on a bad one), fed by every resolver branch. None = not declared.
    declared_run_limits: Optional[dict] = None
    # trinity-enterprise#15: staged backend-materialized snapshot for the
    # "copy" import intent. When set, `github_repo_for_agent` stays None by
    # design — the container gets NO GitHub env, no git-config row, no PAT.
    copy_snapshot: Optional["snapshot_import.SnapshotStaging"] = None
    # ent#1173 (AC-2): bytes of a GitHub template's bundled avatar file (avatar.webp
    # or avatar.png). None when no such file exists or fetch failed. Installed
    # after `_register_agent` via `_install_bundled_avatar_bytes`.
    bundled_avatar_bytes: Optional[bytes] = None
    # #4570: the GitHub template's own `avatar_prompt` (its template.yaml, read
    # as `source_metadata`), seeded with the installed file so `avatar_url`
    # resolves. None when the template declares none.
    bundled_avatar_prompt: Optional[str] = None


@dataclass
class _RollbackHandles:
    """The exact handles the except/else roll back (AC #3). Every field is
    defaulted and the ORCHESTRATOR is the sole populator — the phase-helpers
    never touch it, so the caught behavior is byte-identical to the monolith."""
    agent_name: str = ""
    agent_mcp_key: object = None
    git_instance_id: Optional[str] = None
    github_repo_for_agent: Optional[str] = None
    ephemeral_slot_reserved: bool = False
    ephemeral_owner_id: Optional[int] = None
    # ent#313: wall-clock instant captured immediately BEFORE the docker block.
    # A container carrying a `trinity.created` label older than this existed
    # before this attempt, so this attempt did not create it and must not
    # remove it. See `_reclaim_failed_creation_container`.
    container_floor_ts: Optional[str] = None
    # trinity-enterprise#15: copy-intent snapshot cleanup — the staged clone
    # dir (always removable) and the volume THIS attempt pre-populated (set
    # only after `_prepopulate_workspace_from_template` succeeds, so the
    # rollback never removes a volume another owner claims; removing it keeps
    # the #1667 leftover-volume guard from 409ing the user's retry).
    copy_staging_dir: Optional[str] = None
    copy_volume_name: Optional[str] = None
    # trinity-enterprise#1597 (E5): the provider prepared the managed model
    # source for this create, so a rollback tells it to abandon.
    model_source_prepared: bool = False


def _apply_ephemeral_pregates(config: AgentConfig, current_user: User) -> Optional[str]:
    """trinity-enterprise#69 ghost pre-gates — ALL before any side effect.

    Returns the stamped `ephemeral_expires_at` (None for a non-ghost) and, for a
    ghost, mutates `config.name` to the unique `{base}-{hex8}` suffix. Raises the
    gate HTTPExceptions in priority order (entitlement → fork-conflict →
    spawn-recursion → spawn-rate-limit → ttl-ceiling → name-allocation).
    """
    ephemeral_expires_at = None
    if config.ephemeral:
        # Entitlement-gated creation surface (the lifecycle mechanics below
        # are edition-agnostic; only creating WITH a budget is gated).
        if not entitlement_service.is_entitled("ephemeral_agents"):
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "Ephemeral agents are not available in this edition.",
                    "code": "ephemeral_not_entitled",
                },
            )
        # fork_to_own makes a durable user-owned repo — pointless for a ghost.
        if config.fork_to_own:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "fork_to_own cannot be combined with ephemeral.",
                    "code": "ephemeral_fork_to_own_conflict",
                },
            )
        # An ephemeral agent must not spawn ephemeral agents (chain-spawn
        # depth-1 kill; belt to the key-fence braces in dependencies.py).
        if current_user.agent_name:
            parent_info = db.get_agent_ephemeral_info(current_user.agent_name)
            if isinstance(parent_info, dict) and parent_info.get("is_ephemeral"):
                raise HTTPException(
                    status_code=403,
                    detail={
                        "error": "Ephemeral agents cannot spawn ephemeral agents.",
                        "code": "ephemeral_spawn_recursion",
                    },
                )
            # Per-parent spawn rate limit (agent-scoped callers only) —
            # resets never compound across generations because of the
            # recursion refusal above.
            rate_limiter.enforce(
                f"agent_spawn:{current_user.agent_name}",
                int(os.getenv("EPHEMERAL_SPAWN_RATE_LIMIT", "10")),
                int(os.getenv("EPHEMERAL_SPAWN_RATE_WINDOW_S", "3600")),
                detail="Ephemeral spawn rate limit exceeded for this agent.",
            )
        # TTL is ALWAYS stamped (no immortal ghost): default to the platform
        # ceiling when only max_executions was given.
        ttl_ceiling = get_ephemeral_ttl_ceiling_seconds()
        ttl = config.ephemeral.ttl_seconds or ttl_ceiling
        if ttl > ttl_ceiling:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": f"ttl_seconds exceeds the platform ceiling ({ttl_ceiling}s).",
                    "code": "ephemeral_ttl_exceeds_ceiling",
                },
            )
        ephemeral_expires_at = to_utc_iso(
            datetime.now(timezone.utc) + timedelta(seconds=ttl)
        )
        # Server-suffixed name: unique-by-construction, so a discarded ghost's
        # KEEP-policy execution rows are never inherited by a successor and
        # concurrent fan-out spawns can share a base name. 8 hex chars (review
        # M3): 4 would collide at fan-out scale (~300 spawns of one base name
        # within the 90d execution-row retention ≈ 50% birthday odds), and a
        # collision inherits the dead ghost's terminal rows → stillborn ghost.
        base_name = config.name[:48]
        for _ in range(5):
            candidate = f"{base_name}-{secrets.token_hex(4)}"
            if not (
                get_agent_by_name(candidate)
                or db.is_agent_name_reserved(candidate)
            ):
                config.name = candidate
                break
        else:
            raise HTTPException(
                status_code=409,
                detail="Could not allocate a unique ephemeral agent name",
            )
    return ephemeral_expires_at


def leftover_workspace_volume_detail(name: str) -> str:
    """The #1667 refusal text, shared by create's 409 and apply's dry-run
    blocker (trinity-enterprise#984), so both say the same thing."""
    volume = f"agent-{name}-workspace"
    return (
        f"Data volume '{volume}' already exists and no agent "
        f"claims it, so its contents would silently become this "
        f"agent's home directory. Refusing to adopt another agent's "
        f"leftover data. Remove it (docker volume rm "
        f"{volume}) or choose a different name. Only volumes this "
        f"install labelled as its own are reclaimed automatically; one "
        f"created before that label existed stays until it is removed by "
        f"hand."  # #3214: the sweep never reclaims an unlabelled volume
    )


async def workspace_volume_exists(name: str) -> bool:
    """Does `agent-<name>-workspace` exist? (#1667, trinity-enterprise#984)

    `False` on NotFound, `True` when the volume exists, and RAISES on any
    other error (including no Docker client).
    """
    if not docker_service.get_docker_client():
        raise RuntimeError("Docker is not available")
    try:
        await volume_get(f"agent-{name}-workspace")
    except docker.errors.NotFound:
        return False
    return True


@dataclass(frozen=True)
class CreateVolumeRefusal:
    """A volume create refuses to adopt for a name (`create_volume_refusal`)."""

    kind: str    # e.g. "workspace_volume_leftover"; apply's blocker is `member_<kind>`
    volume: str  # the Docker volume to remove
    detail: str  # create's 409 text, also apply's blocker detail


async def side_volumes_present(name: str) -> list[str]:
    """#4889: which of `agent-<name>-public` / `-shared` exist. Create mounts
    both by name (get-then-create), so a leftover one would hand a new agent
    another agent's files. RAISES when it cannot answer (no Docker client, or
    Docker cannot say): unknown is never "absent"."""
    if not docker_service.get_docker_client():
        raise RuntimeError("Docker is not available")
    present = []
    for suffix in ("public", "shared"):
        vol = f"agent-{name}-{suffix}"
        try:
            await volume_get(vol)
        except docker.errors.NotFound:
            continue
        present.append(vol)
    return present


def leftover_side_volumes_detail(name: str, present: list[str]) -> str:
    """Create's 409 for leftover public/shared volumes (#4889)."""
    return (
        f"Data volume(s) {', '.join(present)} still exist from an earlier agent "
        f"named '{name}', so the new agent would mount them. Refusing until "
        "they are removed: labelled volumes are reclaimed automatically after a grace "
        "period, an admin can remove them now (docker volume rm), or pick a different name.")


async def create_volume_refusal(name: str) -> Optional[CreateVolumeRefusal]:
    """Does create refuse `name` over a leftover volume? None -> it proceeds.

    The one answer both callers use, so they agree by construction
    (trinity-enterprise#984): create's guards raise it as a 409
    (`_guard_leftover_workspace_volume`, `_guard_leftover_side_volumes`), and
    apply's snapshot (`system_service.read_apply_snapshot`) refuses the member
    before its dry run can say `create`. A new create-time volume refusal goes
    HERE.

    RAISES when it cannot answer (including no Docker client); each caller
    picks its own policy: create proceeds on a workspace probe error and
    refuses (503) on a public/shared one, apply refuses with a retryable read
    failure.
    """
    if await workspace_volume_exists(name):
        return CreateVolumeRefusal(
            kind="workspace_volume_leftover",
            volume=f"agent-{name}-workspace",
            detail=leftover_workspace_volume_detail(name),
        )
    present = await side_volumes_present(name)
    if present:
        return CreateVolumeRefusal(
            kind="data_volume_leftover",
            volume=" ".join(present),
            detail=leftover_side_volumes_detail(name, present),
        )
    return None


async def _guard_leftover_workspace_volume(
    config: AgentConfig,
    adopt_existing_workspace: bool,
    docker_available: Optional[bool] = None,
) -> None:
    """#1667: refuse a leftover workspace volume that NOTHING claims unless the
    caller explicitly declares an adopt. Raised BEFORE the docker try-block so
    the 409 isn't flattened to a generic 500 (nothing is built yet to roll
    back). Ghosts are volume-less, so they never reach here.

    #4406: create passes `docker_available` from the one client read it also
    uses to decide whether to build the container. Two separate reads could
    disagree while Docker reconnects: this check skipped on None, then the
    build saw the client and silently adopted a leftover volume."""
    if docker_available is None:
        docker_available = bool(docker_service.get_docker_client())
    if (
        not config.ephemeral
        and not adopt_existing_workspace
        and docker_available
    ):
        try:
            refusal = await create_volume_refusal(config.name)
        except Exception as e:  # noqa: BLE001 — a probe failure must not block creation
            logger.warning(
                "[#1667] could not probe workspace volume %s (%s); proceeding",
                f"agent-{config.name}-workspace",
                e,
            )
            return
        if refusal is not None:
            raise HTTPException(status_code=409, detail=refusal.detail)


async def _guard_leftover_side_volumes(
    config: AgentConfig,
    docker_available: Optional[bool] = None,
) -> None:
    """#4889 (trinity-pm ruling): refuse a name while
    `agent-<name>-public` or `-shared` still exists — for EVERY caller and
    whatever the adopt flag, which only ever covers the workspace deploy-local
    just wrote. The classic case is a deleted agent's originals that could not
    be removed after its record moved to an archive name. The name is blocked
    until they are gone (the orphan sweep reclaims a labelled one; an admin
    removes the rest). The probe and the 409 text are `create_volume_refusal`'s
    (`side_volumes_present`), so apply's dry run refuses the same name. Fails
    CLOSED when Docker is reachable but cannot answer; no Docker client at all
    builds nothing. #4406: create passes `docker_available` from its one
    client read, as for `_guard_leftover_workspace_volume`."""
    if config.ephemeral:
        return
    if docker_available is None:
        docker_available = bool(docker_service.get_docker_client())
    if not docker_available:
        return
    try:
        present = await side_volumes_present(config.name)
    except Exception as e:  # noqa: BLE001 — unknown is never "absent"
        logger.warning("[#4889] could not probe the data volumes of %s: %s", config.name, e)
        raise HTTPException(status_code=503, detail=(
            f"Could not check whether the name '{config.name}' still has "
            "another agent's data volumes; nothing was created. Retry."))
    if present:
        raise HTTPException(
            status_code=409, detail=leftover_side_volumes_detail(config.name, present))


# ent#123: owner/repo charset guard. The repo path is interpolated into
# startup.sh's `eval`-built clone command; the PAT-ful REST validation only
# blocked garbage incidentally, and the tokenless path replaces REST with a
# git-transport probe — so the barrier must be explicit, not incidental.
# GitHub's own owner/repo charset is a subset of this.
_GITHUB_REPO_PATH_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

# trinity#4165: the ref after `@` is a branch OR a tag, taken whole. It is
# interpolated into the same eval-built clone command, so the charset stays a
# shell-safety barrier; `.` is allowed (a release tag such as `v1.2.0`) minus
# the git ref-format shapes a dotted ref cannot take: `..`, a component that
# starts with `.`, a trailing `.` or `.lock` — and a leading `-`, which every
# live site passes as a value today but `git checkout "<ref>"` would read as
# an option (review I5: one shell edit away from an option injection).
_GITHUB_REF_RE = re.compile(r"^(?!-)(?!.*\.\.)(?!\.)(?!.*/\.)(?!.*\.$)(?!.*\.lock$)[A-Za-z0-9_./-]+$")


def _parse_github_ref(config: AgentConfig) -> tuple[str, str, Optional[str]]:
    """GIT-002: parse `github:owner/repo[@ref]` into `(template_lookup,
    repo_path, url_branch)`. Mutates `config.source_branch` when a ref (a
    branch or a tag) is present in the URL; an unusable ref is a 400, never a
    silent fall-back to the default branch (trinity#4165)."""
    template_str = config.template[7:]  # Remove "github:" prefix
    url_branch = None
    if "@" in template_str:
        template_str, url_branch = template_str.rsplit("@", 1)
        if not url_branch:
            url_branch = None  # `repo@` with nothing after it: no ref given
        elif _GITHUB_REF_RE.match(url_branch):
            config.source_branch = url_branch
            logger.info(f"GIT-002: Parsed branch from URL: {url_branch}")
        else:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Invalid ref in github:owner/repo@ref. Use a branch or tag "
                    "name with letters, digits, '.', '_', '-' or '/' (no '..', "
                    "no component starting with '.', no trailing '.' or '.lock', "
                    "no leading '-')."
                ),
            )

    if "/" in template_str and not _GITHUB_REPO_PATH_RE.match(template_str):
        raise HTTPException(
            status_code=400,
            detail=(
                "Invalid GitHub repository reference. Use github:owner/repo "
                "with letters, digits, '.', '_' or '-' only."
            ),
        )

    # Reconstruct template ID without branch for lookup
    template_lookup = f"github:{template_str}" if url_branch else config.template
    return template_lookup, template_str, url_branch


# #3725: the labels the create path uses when it names a tier to a person —
# never a token value, never a URL.
_TIER_LABELS = {
    "per_agent": "agent GitHub token",
    "per_user": "your saved GitHub token",
    "global": "platform GitHub token",
    "none": "anonymous API read",
    "anonymous": "anonymous read",
    "app": "the GitHub App",
}

# trinity-enterprise#1279: ceiling on the create-time app-tier lookup. A cold
# cache costs an installation lookup plus a mint.
_APP_TOKEN_TIMEOUT = 20


async def _create_time_token(repo: str, owner_id: Optional[int]) -> tuple:
    """``(token, tier)`` for the create-time GitHub reads of ``repo``.

    The PAT ladder of ``resolve_github_pat`` with the GitHub App between the
    per-user and the platform token (trinity-enterprise#1279,
    ``settings_service.resolve_github_token``). A tier ``"app"`` token expires
    within the hour: it is used for this create's reads and probes and never
    baked or persisted (the container gets the broker flag instead).

    A covered repo whose token cannot be produced is a 503, never a fall back
    to the platform PAT.

    An app installed on "All repositories" is a 400. The repositories picked on
    GitHub are the list creators may build agents from, and Trinity does not
    check a creator's own access to them. Running agents are not affected.

    When the installation's repository selection is unknown (a provider that
    does not report it, or a grant that is gone by the second read), the app's
    token is not used: the create gets the PAT ladder's answer, as on an
    install with no provider.
    """
    if not github_token_provider.has_provider():
        # No provider registered (every OSS install): the PAT ladder as before.
        return resolve_github_pat(owner_id=owner_id)

    from services.settings_service import resolve_github_token

    async def _resolve() -> tuple:
        token, tier, _expires_at = await resolve_github_token(repo, owner_id=owner_id)
        # The provider caches the token, so reading the grant mints nothing new.
        grant = await github_token_provider.token_for_repo(repo) if tier == "app" else None
        return token, tier, grant

    try:
        token, tier, grant = await asyncio.wait_for(_resolve(), _APP_TOKEN_TIMEOUT)
    except (github_token_provider.GithubTokenUnavailable, asyncio.TimeoutError):
        raise HTTPException(
            status_code=503,
            detail={
                "error": (
                    f"The GitHub App covers '{repo}' but could not issue a "
                    f"token for it. Check that the app is installed and not "
                    f"suspended, then retry."
                ),
                "code": "GITHUB_APP_TOKEN_UNAVAILABLE",
            },
        ) from None
    if tier == "app" and (grant is None or grant.repository_selection is None):
        # The selected-repositories list is the allowlist. A provider that does
        # not report it, or a grant that vanished between the two reads, cannot
        # be checked, so the app's token is not used for the create: it gets
        # the PAT ladder's answer, as with no provider.
        return resolve_github_pat(owner_id=owner_id)
    if grant is not None and grant.repository_selection == "all":
        raise HTTPException(
            status_code=400,
            detail={
                "error": (
                    "The GitHub App is installed on all repositories of the "
                    "account, so no agent can be created through it. In the "
                    "app's installation settings on GitHub, choose 'Only "
                    "select repositories' and pick the agents' repositories, "
                    "then retry in about 5 minutes."
                ),
                "code": "GITHUB_APP_ALL_REPOSITORIES",
            },
        )
    return token or "", tier


_DEFAULT_GIT_BASE_URL = "https://github.com"


def _attempt_status(reason: Optional[str]) -> str:
    """A `reason` reduced to the status CATEGORY a person may see (#3725):
    `ok`, `HTTP <n>`, `template refused` (an ent#314 code) or `network error`.
    Never `str(e)` — an httpx message can quote the request URL and the
    response body."""
    if not reason:
        return "ok"
    if reason.startswith("HTTP "):
        return " ".join(reason.split()[:2])
    head = reason.split(":", 1)[0]
    if re.fullmatch(r"template_[a-z_]+", head):
        return "template refused"
    return "network error"


@dataclass
class TemplateRead:
    """What `_read_source_template` learned (#3725).

    `metadata`/`reason` keep the `(metadata, reason)` contract both consumers
    read. `read_tier` is the tier whose answer `reason` is — the preferred
    tier when the first read decided, a later token tier, `"anonymous"` for the
    credential-free path, or `None` when no path could read. `attempts` lists
    every path tried as `{"tier", "status"}` with status CATEGORIES only, for
    the refusal's `detail` and the WARNING."""
    metadata: dict
    reason: Optional[str]
    read_tier: Optional[str]
    read_pat: Optional[str]
    preferred_reason: Optional[str]
    attempts: list = field(default_factory=list)


async def _read_source_template(
    repo: str, pat: Optional[str], ref: Optional[str], *,
    tier: str = "none", owner_id: Optional[int] = None,
) -> TemplateRead:
    """The ONE creation-time read of a `github:` template's `template.yaml`.

    Deliberately NOT the catalog's `gh_template` (trinity-enterprise#89 R2):
    that dict comes from `_get_cached_metadata`, which reads with the **global
    platform** PAT off the **default branch** through a 10-minute per-process
    cache. Creation resolves its PAT completely differently (per-agent ->
    per-user -> global, ent#162), so a user creating from their own private repo
    with their own token would clone successfully and then read zero
    declarations with no signal at all — the exact silent-ignore class this
    feature exists to close, reintroduced one layer up.

    ent#89 wrote that warning about `schedules:` and then the ent#14 fork gate
    was built on the catalog dict anyway, one line below the call site that had
    already read the file correctly (trinity-enterprise#14 S2). So this returns
    the whole `(metadata, reason)` pair and BOTH consumers — the schedules
    normalizer and the `fork_to_own` gate — read it. One set of credentials,
    one ref, and no second source that can disagree.

    Non-fatal by construction for schedules (the normalizer is total, and any
    failure yields `{}` plus a WARNING naming the repo, the ref and the reason).
    The `reason` is what makes the gate's fail-closed decision possible.

    #3725 — the read must not hinge on ONE tier's token. The first read is
    today's call, unchanged (same function, same PAT, same ref); a 200 or a
    clean 404 there decides as it always has, with no further call. Only when
    its reason is UNREADABLE does a chain run:

    1. the remaining tiers of `resolve_github_pat_candidates` (resolver order,
       value-deduplicated, the tier already tried skipped). Only a 200 ends
       this walk — a 404 from a fallback token is "this token cannot see it",
       never absence (ent#14 S2: the private-`required` false pass);
    2. the credential-free path: `probe_anonymous_ref` (the ref from
       `@ref` as `refs/heads/<r>` or `refs/tags/<r>`, else HEAD) proves the repo public AND
       pins the ref to a SHA; `_fetch_template_yaml_raw_result(repo, sha)`
       reads that exact tree with no token. A 404 THERE is definitive absence
       (public repo, pinned commit, no file) and clears the earlier
       rejections. Skipped fail-closed on a non-default `TRINITY_GIT_BASE_URL`,
       where the probe and the raw host would disagree.

    Every read runs off the event loop (`asyncio.to_thread`): the reads touch
    no DB, and three 10 s reads plus a 15 s probe would otherwise block it.
    """
    attempts: list = []

    # Step 1 — today's read, byte-identical. ent#89's alias seam
    # (`crud.fetch_template_metadata_result_for_create`) stays the target.
    metadata, reason = await asyncio.to_thread(
        fetch_template_metadata_result_for_create, repo, pat=pat, ref=ref
    )
    preferred_reason = reason
    attempts.append({"tier": tier, "status": _attempt_status(reason)})
    if not metadata_reason_is_unreadable(reason):
        return TemplateRead(metadata, reason, tier, pat, preferred_reason, attempts)
    if tier == "app":
        # trinity-enterprise#1279: the app covers this repo, so the PAT tiers
        # and the credential-free path are not consulted (no PAT fallback for
        # a covered repo, 11.20 FR-4). The reason stands as the app's answer.
        return TemplateRead({}, reason, None, None, preferred_reason, attempts)

    # Step 2 — the remaining token tiers. Only a 200 answers.
    tried = {pat} if pat else set()
    for candidate_pat, candidate_tier in resolve_github_pat_candidates(owner_id=owner_id):
        if candidate_tier == tier or candidate_pat in tried:
            continue
        tried.add(candidate_pat)
        c_metadata, c_reason = await asyncio.to_thread(
            fetch_template_metadata_result_for_create, repo, pat=candidate_pat, ref=ref
        )
        attempts.append({"tier": candidate_tier, "status": _attempt_status(c_reason)})
        if c_reason is None:
            return TemplateRead(c_metadata, None, candidate_tier, candidate_pat,
                                preferred_reason, attempts)
        # An unreadable reason from a later tier is what the gate sees if
        # nothing else answers — never a token-tier 404, which reads as absence.
        if metadata_reason_is_unreadable(c_reason):
            reason = c_reason

    # Step 3 — the credential-free path.
    base = os.getenv("TRINITY_GIT_BASE_URL", _DEFAULT_GIT_BASE_URL).rstrip("/")
    if base != _DEFAULT_GIT_BASE_URL:
        attempts.append({"tier": "anonymous",
                         "status": "skipped (non-github.com git base)"})
        return TemplateRead({}, "anonymous read skipped: non-github.com git base",
                            None, None, preferred_reason, attempts)
    outcome, sha = await git_service.probe_anonymous_ref(repo, ref)
    if outcome == "ok":
        r_metadata, r_reason = await asyncio.to_thread(
            template_service._fetch_template_yaml_raw_result, repo, sha
        )
        attempts.append({"tier": "anonymous", "status": _attempt_status(r_reason)})
        if r_reason is None or r_reason.startswith("HTTP 404"):
            # Read, or definitively absent: a pinned commit of a public repo.
            return TemplateRead(r_metadata, r_reason, "anonymous", None,
                                preferred_reason, attempts)
        return TemplateRead({}, f"anonymous read: {r_reason}", None, None,
                            preferred_reason, attempts)
    status = {
        "unavailable": "repository is private or does not exist",
        "missing_ref": "branch or tag not found",
    }.get(outcome, "network error")
    attempts.append({"tier": "anonymous", "status": status})
    return TemplateRead({}, f"anonymous read: {status}", None, None,
                        preferred_reason, attempts)


def _declared_schedules_for_snapshot(snapshot) -> list:
    """Normalized `schedules:` for a copy-intent agent, read from the STAGED
    tree (trinity-enterprise#15) — the snapshot's exact content is the truth,
    so no API re-fetch (which could see a different ref). Non-fatal by
    construction, mirroring `_declared_schedules_for_github`."""
    template_yaml = Path(snapshot.staging_dir) / "template.yaml"
    if not template_yaml.is_file():
        return []
    try:
        metadata = load_template_yaml(template_yaml.read_text(encoding="utf-8"))
        if not isinstance(metadata, dict):
            return []
        return normalize_declared_schedules(metadata.get("schedules"))
    except Exception as e:  # noqa: BLE001 — schedules are advisory, never fatal
        logger.warning(
            "snapshot-import: could not read template.yaml schedules for %s: %s",
            snapshot.source_repo, e,
        )
        return []


def _declared_plugins_for_snapshot(snapshot) -> dict:
    """Normalized `plugins:` for a copy-intent agent, read from the STAGED tree
    (#1704) — twin of `_declared_schedules_for_snapshot`. Non-fatal: plugins are
    advisory, so any read failure yields the opt-in empty declaration."""
    template_yaml = Path(snapshot.staging_dir) / "template.yaml"
    if not template_yaml.is_file():
        return {}
    try:
        metadata = load_template_yaml(template_yaml.read_text(encoding="utf-8"))
        if not isinstance(metadata, dict):
            return {}
        return normalize_declared_plugins(metadata.get("plugins"))
    except Exception as e:  # noqa: BLE001 — plugins are advisory, never fatal
        logger.warning(
            "snapshot-import: could not read template.yaml plugins for %s: %s",
            snapshot.source_repo, e,
        )
        return {}


def _template_for_snapshot(snapshot) -> dict:
    """The staged tree's parsed `template.yaml` for a copy-intent agent, or `{}`
    when it is absent or unreadable (#4723). Read for the runtime and the
    declared model, which this branch used to leave at the defaults. Non-fatal,
    like its siblings: `{}` declares nothing, so both stay as they were."""
    template_yaml = Path(snapshot.staging_dir) / "template.yaml"
    if not template_yaml.is_file():
        return {}
    try:
        metadata = load_template_yaml(template_yaml.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001 — advisory, never fatal
        logger.warning(
            "snapshot-import: could not read template.yaml runtime for %s: %s",
            snapshot.source_repo, e,
        )
        return {}
    return metadata if isinstance(metadata, dict) else {}


def _declared_library_skills_for_snapshot(snapshot) -> list:
    """Normalized `library_skills:` for a copy-intent agent, read from the
    STAGED tree (§21.3.4) — twin of `_declared_plugins_for_snapshot`. Non-fatal:
    any read failure yields the empty declaration."""
    template_yaml = Path(snapshot.staging_dir) / "template.yaml"
    if not template_yaml.is_file():
        return []
    try:
        metadata = load_template_yaml(template_yaml.read_text(encoding="utf-8"))
        if not isinstance(metadata, dict):
            return []
        return normalize_declared_library_skills(metadata.get("library_skills"))
    except Exception as e:  # noqa: BLE001 — advisory, never fatal
        logger.warning(
            "snapshot-import: could not read template.yaml library_skills for %s: %s",
            snapshot.source_repo, e,
        )
        return []


def _declared_metrics_for_snapshot(snapshot) -> list:
    """Normalized `metrics:` for a copy-intent agent, read from the STAGED tree
    (ent#477) — twin of `_declared_schedules_for_snapshot`. Non-fatal: a
    declaration the backend cannot read must never cost a creation."""
    template_yaml = Path(snapshot.staging_dir) / "template.yaml"
    if not template_yaml.is_file():
        return []
    try:
        metadata = load_template_yaml(template_yaml.read_text(encoding="utf-8"))
        if not isinstance(metadata, dict):
            return []
        return metric_registry.declared_metrics_from_template(metadata)
    except Exception as e:  # noqa: BLE001 — metrics are advisory, never fatal
        logger.warning(
            "snapshot-import: could not read template.yaml metrics for %s: %s",
            snapshot.source_repo, e,
        )
        return []


def _gate_tokenless_request(
    config: AgentConfig, github_pat: str, *, rejected_tier: Optional[str] = None
) -> Optional[str]:
    """ent#123: admit or reject a github-template create with no PAT.

    ``resolve_github_pat`` returns an EMPTY STRING (not None) when no tier
    has a token — normalize to None so every downstream consumer can rely
    on truthiness. A tokenless request is allowed only in source mode
    (pull-only): working-branch mode pushes a new branch at container boot,
    which is impossible anonymously. ``source_mode`` is Optional[bool], so
    the falsy check deliberately catches an explicit None too. Fork-to-own
    passes through — the user's own PAT becomes the write identity later.
    The public-vs-private decision is NOT made here (this helper is sync);
    it happens in ``_validate_github_access`` via the anonymous ls-remote
    probe.
    """
    if github_pat:
        return github_pat
    if not config.fork_to_own and not config.source_mode:
        if rejected_tier:
            # #3725: re-gated after an identity swap — "add your token" to a
            # user who HAS one would be misleading; name what was rejected.
            label = _TIER_LABELS.get(rejected_tier, rejected_tier)
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Bidirectional git sync requires write credentials, and "
                    f"{label} was rejected by GitHub (HTTP 401) — update your "
                    f"GitHub token in Settings (or ask an admin to configure "
                    f"the platform token), or create the agent in source mode "
                    f"(pull-only)."
                ),
            )
        raise HTTPException(
            status_code=400,
            detail=(
                "Bidirectional git sync requires write credentials — add "
                "your GitHub token in Settings (or ask an admin to configure "
                "the platform token), or create the agent in source mode "
                "(pull-only)."
                + _app_not_installed_note()
            ),
        )
    return None


def _app_not_installed_note(repo: Optional[str] = None) -> str:
    """trinity-enterprise#1279: with a GitHub App configured, a create that
    found no token for the repo means the app is not installed on it."""
    if not github_token_provider.is_configured():
        return ""
    where = f"'{repo}'" if repo else "this repository"
    return (f" The GitHub App configured on this platform is not installed on "
            f"{where}; installing it there also works.")


def _resolve_github_repo_and_pat(
    config: AgentConfig, current_user: User, template_lookup: str, repo_path: str,
    resolved: Optional[tuple] = None,
) -> tuple[Optional[dict], str, Optional[str], str]:
    """Resolve `(gh_template, github_repo, github_pat, github_pat_tier)` for a
    github template. Prefers the predefined catalog entry; otherwise treats the
    ref as a dynamic `owner/repo`. Mutates `config.resources`/`config.mcp_servers`
    for a predefined template.

    ``resolved`` (trinity-enterprise#1279) is the ``(token, tier)`` the caller
    already resolved with ``_create_time_token``, which can answer tier
    ``"app"``. Without it the PAT ladder is resolved here."""
    gh_template = get_github_template(template_lookup)

    def _resolve(owner_id):
        return resolved if resolved is not None else resolve_github_pat(owner_id=owner_id)

    # ent#162: the PAT resolver prefers THIS creator's personal token
    # over the shared admin PAT. `current_user.id` is the owner user id
    # (agent-scoped keys resolve to their owner), so resolution keys on
    # ownership only — never a calling/sharing principal. `github_pat_tier`
    # records which tier supplied the token, so the persist site below
    # writes a per-agent PAT only for a deliberate identity (per-user /
    # fork), never the global fallback (see Decision 2 in the resolver
    # docstring). NOTE: agent creation requires role creator+ (ROLE-001);
    # an invited user seeded as `user` (#314) cannot reach this path until
    # promoted — a per-user PAT does not itself grant creation rights.
    creator_user_id = current_user.id

    if gh_template:
        # Pre-defined GitHub template from config.py
        github_repo = gh_template["github_repo"]

        # Resolve the GitHub PAT: per-agent → this owner's per-user
        # (live) → global (ent#162). Prefers the creator's own token so a
        # non-admin is not confined to the admin PAT's repo scope.
        # Fork-to-own (#93) doesn't need it — the user's PAT is the
        # write identity and public templates clone unauthenticated.
        github_pat, github_pat_tier = _resolve(creator_user_id)
        github_pat = _gate_tokenless_request(config, github_pat)

        config.resources = gh_template.get("resources", config.resources)
        config.mcp_servers = gh_template.get("mcp_servers", config.mcp_servers)
        return gh_template, github_repo, github_pat, github_pat_tier

    # Dynamic GitHub template - use any github:owner/repo[@branch] format
    # Note: Branch was already parsed above; repo_path already has branch removed
    if "/" not in repo_path:
        raise HTTPException(
            status_code=400,
            detail="Invalid GitHub template format. Use: github:owner/repo or github:owner/repo@branch"
        )

    # Resolve the GitHub PAT: per-agent → this owner's per-user
    # (live) → global (ent#162). Prefers the creator's own token so a
    # non-admin can clone a private repo the admin PAT can't see.
    github_pat, github_pat_tier = _resolve(creator_user_id)
    github_pat = _gate_tokenless_request(config, github_pat)

    logger.info(f"Using dynamic GitHub template: {repo_path} (branch: {config.source_branch})")
    return None, repo_path, github_pat, github_pat_tier


def _metadata_unavailable_detail(template: str, attempts: Optional[list]) -> dict:
    """The 503 `TEMPLATE_METADATA_UNAVAILABLE` detail (#3725): one human
    sentence listing each path tried as `label: status-category`, the remedy
    keyed on the FIRST rejection, and the machine-readable `attempts`. Status
    categories only — never `str(e)`, a token or a URL. Without `attempts`
    (older callers) today's text is kept verbatim."""
    if not attempts:
        return {
            "error": (
                f"Could not read '{template}' template metadata from "
                f"GitHub, so Trinity cannot tell whether this template must "
                f"be copied into a repo you own. Refusing rather than "
                f"guessing. This is usually a transient GitHub rate limit — "
                f"retry shortly, or configure a platform GitHub token in "
                f"Settings to raise the limit from 60 to 5000 requests/hour."
            ),
            "code": "TEMPLATE_METADATA_UNAVAILABLE",
        }
    tried = "; ".join(
        f"{_TIER_LABELS.get(a['tier'], a['tier'])}: {a['status']}" for a in attempts
    )
    first = attempts[0]
    status = first["status"]
    if status == "HTTP 401" and first["tier"] in ("per_user", "per_agent"):
        remedy = "GitHub rejected that token — update it in Settings."
    elif status == "HTTP 401":
        remedy = ("GitHub rejected the platform token — ask an admin to "
                  "update it in Settings.")
    elif status == "HTTP 403":
        remedy = ("GitHub rate-limited or refused that request — retry "
                  "shortly, or add a GitHub token with access in Settings.")
    elif status == "template refused":
        remedy = "The template's template.yaml was refused by the parser — fix the file."
    elif status == "network error":
        remedy = "GitHub was unreachable — retry shortly."
    else:
        remedy = ("If the repository is private, add a GitHub token that can "
                  "read it in Settings; otherwise retry shortly.")
    return {
        "error": (
            f"Could not read '{template}' template metadata, so Trinity "
            f"cannot tell whether this template must be copied into a repo "
            f"you own. Refusing rather than guessing. Tried — {tried}. {remedy}"
        ),
        "code": "TEMPLATE_METADATA_UNAVAILABLE",
        "attempts": [dict(a) for a in attempts],
    }


async def _apply_fork_to_own(
    config: AgentConfig,
    current_user: User,
    gh_template: Optional[dict],
    github_repo_for_agent: str,
    github_pat_for_agent: Optional[str],
    github_pat_tier: str,
    url_branch: Optional[str],
    *,
    source_metadata: dict,
    source_metadata_reason: Optional[str],
    allow_unforked_pull_only: bool = False,
    attempts: Optional[list] = None,
) -> tuple[str, Optional[str], str, Optional[str]]:
    """trinity-enterprise#93: enforce a `fork_to_own: required` template and, when
    the caller forks, copy the template into a user-owned repo and return the
    updated `(repo, pat, tier, fork_upstream_repo)`. Runs BEFORE the docker
    try-block so the structured FORK_* errors reach the UI. When the caller is
    NOT forking the inputs pass through unchanged (tier untouched)."""
    # trinity-enterprise#14 F2 — an unreadable template.yaml is UNKNOWN, not absent.
    #
    # The chain this closes, every link verified in source:
    #   _fetch_template_yaml_result()  -> ({}, "HTTP 403") on a rate limit
    #   _build_template()              -> "fork_to_own": None
    #   the test below                 -> `None == "required"` is False
    #   => the gate never fires and the agent is created bound to the SHARED
    #      UPSTREAM TEMPLATE REPO instead of a user-owned copy.
    #
    # `fork_to_own: required` exists precisely to stop that, and the failure is
    # silent: the user's knowledge base ends up in the wrong place with no error.
    # It is the ent#162 class ("a private KB could reach the shared public
    # upstream") reached without any attacker.
    #
    # Pre-existing, but the remote template registry converts it from
    # unreachable to EXPECTED: it re-introduces per-repo GitHub metadata fetches
    # on a DEFAULT install (#1931 had driven them to zero), ships default-on, and
    # its own arithmetic — workers x windows/hr x entries — exceeds GitHub's
    # 60/hr ANONYMOUS limit above ~5 listed repos, while the curated fleet is
    # very likely to include the fork_to_own template (Cornelius).
    #
    # WHICH READ DECIDES (trinity-enterprise#14 S2). Both inputs below come from
    # `_read_source_template` — the creation-path read — and NOT from
    # `gh_template`, whose `metadata_unavailable`/`fork_to_own` are computed from
    # `_get_cached_metadata_result`: the global platform PAT, off the default
    # branch, through a 600s cache. Reading the catalog here failed in both
    # directions at once:
    #
    #   FALSE PASS. GitHub answers 404 — not 403 — for a repo a token cannot
    #   see. So a PRIVATE `fork_to_own: required` template that only the
    #   creator's per-user PAT can read (ent#162, a supported flow) came back
    #   `("HTTP 404" -> absent, fork_to_own=None)`, the gate passed, and the
    #   agent bound to the shared upstream. The precise outcome this gate
    #   exists to prevent, with no attacker involved. Note that fixing only
    #   the availability half would NOT have closed it: the `fork_to_own`
    #   VALUE has to come from the correctly-credentialed read too, which is
    #   why `source_metadata` is threaded in beside the reason.
    #
    #   FALSE REFUSE. A creator whose own PAT reads the template fine was 503'd
    #   because the SHARED cache entry said 403 — for the full 600s TTL, on
    #   every non-forking `github:` create, including the plain
    #   `github:owner/repo` escape hatch.
    #
    # Costs zero extra GitHub calls: `_resolve_template` already made this read
    # one call earlier, for ent#89's schedules, with the PAT that will clone.
    # That last part is the structural argument — the read that DECIDES is now
    # made with the same credentials as the clone that follows, so "we could not
    # see it" and "the agent could not have cloned it" can no longer disagree.
    #
    # Scoped to the branch that is actually unsafe. A caller who IS forking ends
    # up with a user-owned repo whatever the template declares, so an outage must
    # not block them; only the non-forking path has to treat unknown as refuse.
    # A clean HTTP 404 stays "absent" (`metadata_reason_is_unreadable`), so a repo
    # that genuinely ships no template.yaml creates exactly as it always has —
    # and on this path a 404 the creator's own token cannot get past is caught
    # loudly downstream by `_validate_github_access` anyway.
    #
    # The trade is deliberate: creation now depends on GitHub API reachability
    # where it previously depended only on `git clone`. A loud, retryable refusal
    # beats a silent wrong-repo binding — the learnings.md 2026-07-15
    # direction-of-failure rule, applied to a gate instead of a retention window.
    #
    # #3725 — WHICH TOKEN DECIDES. The read above used to be one call with the
    # preferred tier's token, so a saved token GitHub had revoked (401), a
    # rate-limited one (403) or an anonymous REST call over the 60/h cap
    # refused a PUBLIC template any anonymous clone could read — while a
    # platform token that could read it sat one tier down. `_read_source_template`
    # now walks the remaining tiers and then a credential-free path (anonymous
    # `ls-remote` to prove the repo public and pin the ref to a SHA, then the
    # raw file at that SHA) and the refusal below names every path tried. The
    # two ent#14 properties hold by construction: a fallback TOKEN's 404 never
    # reads as absence (only a 200 ends the token walk — the false pass stayed
    # closed), and a template NO path can read still refuses here. Identity
    # follows the read only away from a 401 token — that token would 502 in
    # `_validate_github_access` one step later — never on 403 or an outage,
    # never when forking, and never persisted; a 403 is re-checked over the git
    # transport with the same token instead (`_validate_github_access`).
    if metadata_reason_is_unreadable(source_metadata_reason) and not config.fork_to_own:
        raise HTTPException(
            status_code=503,
            detail=_metadata_unavailable_detail(config.template, attempts),
        )

    # The union, not a precedence: `required` from EITHER read wins. The
    # creation read is the better one (right credentials, pinned ref, no cache),
    # but taking it alone would mean a repo whose default branch declares
    # `required` could be created from an `@branch` that drops the line. Both
    # sources feed one boolean, so this change can only ever REMOVE a false pass
    # relative to the catalog-only gate, never add one.
    declared_fork_modes = {
        (source_metadata or {}).get("fork_to_own"),
        (gh_template or {}).get("fork_to_own"),
    }
    # `allow_unforked_pull_only` is the first-run Cornelius seeder's door and
    # nobody else's (ent#107). What this gate prevents is a PUSH: an agent bound
    # to the shared upstream sending a private knowledge base into a public repo.
    # trinity-enterprise#705 pins that seeder pull-only, so for it the push is
    # unreachable and the gate is guarding something that cannot happen — while
    # the gate itself is unsatisfiable there, since the seeder runs at first boot
    # with no user present and no token to fork with.
    #
    # The flag alone is not trusted. A caller could pass it while building a
    # config that pushes, which would reopen exactly the bind ent#162 closed, so
    # the pinned-pull-only shape is re-checked HERE rather than assumed from the
    # call site — the door opens only for a create that genuinely cannot push.
    seeder_pull_only = (
        allow_unforked_pull_only
        and config.kind == "deployment"
        and config.source_mode is True
        and not config.fork_to_own
    )
    if "required" in declared_fork_modes and not config.fork_to_own and not seeder_pull_only:
        raise HTTPException(
            status_code=400,
            detail={
                "error": (
                    f"Template '{config.template}' requires fork-to-own "
                    f"creation: provide fork_to_own.destination_repo so the "
                    f"agent's repo is your own, not the shared template. The "
                    f"fork uses your personal GitHub token saved in Settings. "
                    f"MCP tools never carry a token; a direct API call may "
                    f"send its own fork_to_own.github_pat."
                ),
                "code": "FORK_TO_OWN_REQUIRED",
            },
        )
    if not config.fork_to_own:
        return github_repo_for_agent, github_pat_for_agent, github_pat_tier, None
    if url_branch:
        raise HTTPException(
            status_code=400,
            detail={
                "error": (
                    "fork_to_own copies the template's default branch; "
                    "the github:owner/repo@branch form is not supported "
                    "with it."
                ),
                "code": "FORK_BRANCH_UNSUPPORTED",
            },
        )
    destination = config.fork_to_own.destination_repo
    # Source-mode rows bypass the UNIQUE(repo, branch) index, so
    # this is the guard against two agents auto-pushing the same
    # destination main. (Re-checked after reservation below — this
    # pre-check is check-then-act with the whole copy in between.)
    bound_agents = db.get_git_config_agent_names_for_repo(destination)
    if bound_agents:
        raise HTTPException(
            status_code=409,
            detail={
                "error": _fork_destination_in_use_message(
                    destination, bound_agents[0], current_user.username
                ),
                "code": "FORK_DESTINATION_IN_USE",
            },
        )
    # Unwrap the SecretStr exactly once; plain str flows inward
    # (docker env, GitHubService header, push auth). #3164: with no form token
    # the creator's SAVED personal token is the write identity — the resolver
    # already found it (`github_pat_tier` per_user) — and the platform token
    # never is (named 400 instead).
    if config.fork_to_own.github_pat is not None:
        user_pat, token_source = config.fork_to_own.github_pat.get_secret_value(), "form"
    elif github_pat_tier in SAVED_TOKEN_TIERS and github_pat_for_agent:
        # This arm makes the creator's saved personal token the new agent's
        # own, a credential bind, so it takes the INTERACTIVE rule
        # (requirements/auth.md §2.8; trinity-enterprise#719): a signed-in
        # session only, the predicate and loopback refusal of
        # `require_interactive`. A key carries its owner's identity, and the
        # saved token stays the owner's to spend.
        from dependencies import is_interactive_principal

        if not is_interactive_principal(current_user) or getattr(
            current_user, "vouched_source_agent", None
        ):
            raise saved_token_needs_a_session()
        user_pat, token_source = github_pat_for_agent, "saved"
    else:
        raise fork_pat_required()
    try:
        fork_result = await fork_template_to_own_repo(
            template_repo=github_repo_for_agent,
            destination_repo=destination,
            user_pat=user_pat,
            read_pat=github_pat_for_agent or "",
            private=config.fork_to_own.private,
        )
    except HTTPException as e:
        detail = e.detail if isinstance(e.detail, dict) else None
        message = (saved_token_message(detail.get("code"), detail.get("error", ""))
                   if token_source == "saved" and detail else None)
        if message is None:
            raise
        raise HTTPException(status_code=e.status_code,
                            detail={**detail, "error": message, "token_source": "saved"}) from e
    fork_upstream_repo = github_repo_for_agent
    github_repo_for_agent = fork_result.destination_repo
    github_pat_for_agent = user_pat
    github_pat_tier = "fork"  # ent#162: a deliberate per-agent identity → persist
    # Pinned semantics: the user's default branch IS the brain —
    # origin main holds captures; auto-sync pushes there.
    config.source_branch = fork_result.default_branch
    config.source_mode = True
    return github_repo_for_agent, github_pat_for_agent, github_pat_tier, fork_upstream_repo


async def _apply_agent_kind_default(
    config: AgentConfig,
    github_repo: str,
    github_pat: Optional[str],
    fork_upstream: Optional[str],
    github_pat_tier: Optional[str] = None,
    catalog_template: bool = False,
) -> dict:
    """trinity-enterprise#705: decide the git mode for a `github:` create.

    "The repository is the agent; the container is a cache of it." An agent
    created AS an agent (`kind` "agent", the default) gets a working branch it
    alone writes, so its heartbeat can keep the repo current. That is only
    granted when its token can actually PUSH to that repo: a template someone
    else owns — a shared public upstream above all — must never receive an
    agent's branches (the ent#162 class), and a token without write access
    would freeze the agent for what looks like a sync failure (#2107). Every
    other case stays pull-only, with the reason recorded:

    - an explicit `source_mode` from the caller wins (existing callers unchanged)
    - fork-to-own is already decided by the fork (it owns its repo)
    - `kind` "deployment" — a deployment of a codebase
    - an ephemeral ghost — its workspace is throwaway (ent#69)
    - no token — nothing can push anonymously (ent#123)
    - only the platform-wide token (tier ``global``) — being ABLE to push is
      not owning the repo. The global PAT is the admin's credential for the
      whole install; on an install where it can write a shared template repo,
      granting on the probe alone would push every creator's agent to a branch
      on that repo (the ent#162 class). Only the creator's own token
      (``per_user``) or the agent's (``per_agent``) can qualify. (No create
      path resolves ``per_agent`` today — the resolver is called without an
      agent name — so that tier is accepted for future callers only.)
    - a catalog template — shared by definition, whoever's token can write it
    - a repository the token's own GitHub account does not own (owner ≠ the
      login ``GET /user`` returns), or whose login could not be read. Even the
      creator's own token is not ownership: a classic ``repo`` PAT or an
      org-wide fine-grained token can write every repo in the member's orgs,
      including the org's shared public template (PR #3020 review). An
      org-owned repo therefore stays pull-only by default; an explicit
      ``source_mode=false`` still asks for a working branch.
    - the push probe refused, or could not be completed

    Mutates `config.source_mode` only in the one granting case.
    """
    kind = config.kind or "agent"
    decision = {"kind": kind, "source_mode": bool(config.source_mode)}
    # Fork first: `_apply_fork_to_own` ASSIGNS `config.source_mode`, and
    # Pydantic v2 records an assigned field in `model_fields_set` — checked
    # the other way round, every fork read as an explicit `source_mode`.
    if config.fork_to_own or fork_upstream:
        return {**decision, "reason": "fork-to-own: the agent owns its fork"}
    if "source_mode" in config.model_fields_set:
        if github_pat_tier == "app" and not config.source_mode:
            # trinity-enterprise#1279: the app needs no credential from the
            # creator, so an explicit working-branch request still has to
            # pass the shared-repository and write-grant checks.
            await _refuse_app_working_branch(
                config, github_repo, catalog_template)
        return {**decision, "reason": "source_mode set explicitly"}
    if kind == "deployment":
        return {**decision, "reason": "a deployment of a codebase: pull-only"}
    if config.ephemeral:
        return {**decision, "reason": "ephemeral agents never auto-push (ent#69)"}
    if not github_pat:
        return {**decision, "reason": "no GitHub token: pull-only"}
    if github_pat_tier == "app":
        return await _apply_app_kind_default(
            config, decision, github_repo, github_pat, catalog_template
        )
    if github_pat_tier not in ("per_agent", "per_user"):
        return {**decision, "reason": (
            "only the platform-wide GitHub token is available, which does not "
            "show the repository is yours: pull-only. Add your own GitHub token "
            "in Settings to give agents a working branch"
        )}
    if catalog_template:
        return {**decision, "reason": (
            f"{github_repo} is a shared catalog template: pull-only. Fork it to "
            f"your own repository to keep this agent's work in git"
        )}
    repo_owner = github_repo.split("/", 1)[0]
    try:
        status, login = await GitHubService(github_pat).validate_token_detailed()
    except Exception as e:  # never let the ownership read fail a create
        logger.warning(f"[ent#705] could not read the token's GitHub login: {e}")
        status, login = "unreachable", None
    if status != "valid" or not login:
        return {**decision, "reason": "could not confirm the repository is yours: pull-only"}
    if login.lower() != repo_owner.lower():
        return {**decision, "reason": (
            f"{github_repo} is owned by {repo_owner}, not your GitHub account "
            f"({login}): pull-only. Fork it to your own repository to keep this "
            f"agent's work in git"
        )}
    outcome, detail = await git_service.probe_push_access(github_repo, github_pat)
    if outcome == "ok":
        config.source_mode = False
        return {**decision, "source_mode": False, "push_verified": True,
                "reason": "the token can push: working branch"}
    if outcome == "denied":
        return {**decision, "reason": (
            f"the token cannot push to {github_repo}: pull-only. Fork it to "
            f"your own repository to keep this agent's work in git"
        )}
    return {**decision, "reason": "push access could not be verified: pull-only"}


async def _app_can_write(github_repo: str) -> Optional[bool]:
    """Does the GitHub App installation grant ``contents: write`` on the repo?
    None when the lookup failed, timed out or found the repo uncovered.

    A provider that reports no permissions mints with ``contents: write`` by
    default, and GitHub refuses that mint on a read-only installation, so a
    token from it is a write grant."""
    try:
        grant = await asyncio.wait_for(
            github_token_provider.token_for_repo(github_repo), _APP_TOKEN_TIMEOUT)
    except (github_token_provider.GithubTokenUnavailable, asyncio.TimeoutError):
        return None
    if grant is None:
        return None
    if not grant.permissions:
        return True
    return grant.permissions.get("contents") in ("write", "admin")


async def _refuse_app_working_branch(
    config: AgentConfig, github_repo: str, catalog_template: bool
) -> None:
    """400 for an explicit working branch through the GitHub App on a catalog
    template or a repository another agent already uses (the ent#162 class),
    or on a repository the installation cannot write to (every push would
    fail)."""
    shared = catalog_template or any(
        n != config.name for n in await asyncio.to_thread(
            db.get_git_config_agent_names_for_repo, github_repo))
    if shared:
        raise HTTPException(
            status_code=400,
            detail={
                "error": (
                    f"{github_repo} is shared (a catalog template, or already "
                    f"used by another agent; a deleted agent counts until it "
                    f"is purged), so the GitHub App will not give "
                    f"this agent a working branch on it. Create it in source "
                    f"mode (pull-only), fork it to your own repository, or use "
                    f"your own GitHub token."
                ),
                "code": "GITHUB_APP_SHARED_REPO",
            },
        )
    can_write = await _app_can_write(github_repo)
    if can_write is None:
        raise HTTPException(
            status_code=503,
            detail={
                "error": (
                    f"Could not check whether the GitHub App can write to "
                    f"{github_repo}. Retry, or create the agent in source mode "
                    f"(pull-only)."
                ),
                "code": "GITHUB_APP_TOKEN_UNAVAILABLE",
            },
        )
    if not can_write:
        raise HTTPException(
            status_code=400,
            detail={
                "error": (
                    f"The GitHub App can read {github_repo} but cannot write "
                    f"to it, so this agent cannot have a working branch there. "
                    f"Give the app Repository permissions → Contents: Read and "
                    f"write, create the agent in source mode (pull-only), or "
                    f"use your own GitHub token."
                ),
                "code": "GITHUB_APP_NO_WRITE",
            },
        )


async def _apply_app_kind_default(
    config: AgentConfig,
    decision: dict,
    github_repo: str,
    token: str,
    catalog_template: bool,
) -> dict:
    """trinity-enterprise#1279: the git mode for a create read through the
    GitHub App.

    The login rule above does not apply: ``GET /user`` answers 403 for an
    installation token, and the repo owner always equals the installation
    account (a private app installs only on the account that owns it). What
    decides is what the installation grants and whether the repo is shared:

    - a catalog template is shared by definition: pull-only
    - the installation does not grant ``contents: write``: pull-only
    - another agent is already bound to the repo, so it is a shared upstream
      (the ent#162 class): pull-only
    - the push probe refused or could not answer: pull-only
    - otherwise: a working branch
    """
    if catalog_template:
        return {**decision, "reason": (
            f"{github_repo} is a shared catalog template: pull-only. Fork it to "
            f"your own repository to keep this agent's work in git"
        )}
    can_write = await _app_can_write(github_repo)
    if can_write is None:
        return {**decision, "reason": (
            f"could not check whether the GitHub App can write to "
            f"{github_repo}: pull-only"
        )}
    if not can_write:
        return {**decision, "reason": (
            f"the GitHub App can read {github_repo} but cannot write to it "
            f"(it needs Repository permissions → Contents: Read and write): "
            f"pull-only"
        )}
    others = [n for n in await asyncio.to_thread(
                  db.get_git_config_agent_names_for_repo, github_repo)
              if n != config.name]
    if others:
        # Never name them: the other agents may belong to someone else.
        return {**decision, "reason": (
            f"{github_repo} is already used by another agent (a deleted agent "
            f"counts until it is purged), so it is a shared repository: pull-only"
        )}
    outcome, _detail = await git_service.probe_push_access(github_repo, token)
    if outcome == "ok":
        config.source_mode = False
        return {**decision, "source_mode": False, "push_verified": True,
                "reason": "the GitHub App can push: working branch"}
    if outcome == "denied":
        return {**decision, "reason": (
            f"the GitHub App cannot push to {github_repo}: pull-only"
        )}
    return {**decision, "reason": "push access could not be verified: pull-only"}


async def _validate_github_access(
    config: AgentConfig,
    github_repo_for_agent: str,
    github_pat_for_agent: Optional[str],
    *,
    will_push: bool = False,
    push_verified: bool = False,
) -> None:
    """#218: validate PAT access to the repo (and branch) before container create,
    so a bad token fails loud here instead of silently in startup.sh. Transient
    network errors are logged and NOT fatal (matches the monolith).

    #2107: when the agent will auto-push (``will_push`` — the
    ``_git_auto_sync_baked`` predicate), READ access is not enough. A token that
    can clone but not push used to pass every check here and then fail each
    15-minute sync for the agent's whole life; ``probe_push_access`` asks the
    receive-pack side, and a refusal fails creation with a 400 naming the fix.

    ent#123 tokenless path: no PAT ⇒ probe over the git transport instead of
    REST (`probe_anonymous_repo_access` — same transport as the container's
    anonymous clone, immune to the anonymous REST rate cap). Unlike the
    PAT-ful path this is FAIL-CLOSED on transient errors: if the probe can't
    reach GitHub the clone would fail too, and with monitoring default-off
    (#1121) a fail-open would produce a silently empty agent.
    """
    if not github_pat_for_agent:
        outcome = await git_service.probe_anonymous_repo_access(
            github_repo_for_agent
        )
        if outcome == "unavailable":
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Repository '{github_repo_for_agent}' was not found or is "
                    f"private. If it is private, add your GitHub token in "
                    f"Settings or ask an admin to configure the platform token."
                    + _app_not_installed_note(github_repo_for_agent)
                ),
            )
        if outcome != "ok":
            raise HTTPException(
                status_code=502,
                detail=(
                    "GitHub is unreachable — could not verify anonymous access "
                    f"to '{github_repo_for_agent}'. Retry shortly, or add a "
                    f"GitHub token."
                ),
            )
        # Repo reachable anonymously. Also verify the source ref exists — a
        # branch or a tag (trinity#4165): source-mode clones `-b <ref>`, and
        # a missing ref would fail the clone with the same silent-empty-agent
        # risk (the credential-less ls-remote helper answers for public repos).
        if config.source_branch:
            ref_ok = await git_service.check_remote_branch_exists(
                github_repo_for_agent, config.source_branch
            )
            if not ref_ok:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Branch or tag '{config.source_branch}' not found in "
                        f"public repository '{github_repo_for_agent}'. Pass the "
                        f"ref explicitly (github:owner/repo@ref) if the "
                        f"repository's default branch is not 'main'."
                    ),
                )
        logger.info(
            f"Validated anonymous access to public repo: {github_repo_for_agent}"
        )
        return

    try:
        gh_service = GitHubService(github_pat_for_agent)
        repo_parts = github_repo_for_agent.split("/", 1)
        if len(repo_parts) == 2:
            try:
                repo_info = await gh_service.check_repo_exists(repo_parts[0], repo_parts[1])
            except GitHubError as e:
                # `getattr`: raises that predate `GitHubError.status` (and
                # test stubs) carry no attribute — treat them as before.
                if getattr(e, "status", None) != 403:
                    raise
                # #3725: a 403 from the REST API (rate limit, SSO, org policy)
                # is not proof the token cannot READ the repo — the git
                # transport is a separate budget and the one the clone uses.
                # Re-check with the SAME token over `ls-remote`, against the
                # branch the agent will clone, and never touch `repo_info` on
                # this branch of the code: nothing here read it.
                outcome, _sha = await git_service.probe_tokened_repo_access(
                    github_repo_for_agent, github_pat_for_agent,
                    config.source_branch or None,
                )
                if outcome == "missing_ref":
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"Branch or tag '{config.source_branch}' not found "
                            f"in repository '{github_repo_for_agent}'."
                        ),
                    )
                if outcome != "ok":
                    logger.warning(
                        "GitHub repository access check failed for %s (git "
                        "transport: %s): %s", github_repo_for_agent, outcome,
                        masked_traceback(e, github_pat_for_agent),
                    )
                    raise HTTPException(
                        status_code=502,
                        detail=(
                            f"Failed to validate GitHub repository access "
                            f"({github_error_words(type(e), getattr(e, 'status', None))}); "
                            f"the git transport could not confirm read access to "
                            f"'{github_repo_for_agent}' either."
                        ),
                    )
                logger.info(
                    f"[#3725] REST answered 403 for {github_repo_for_agent}; "
                    f"read access confirmed over the git transport"
                )
                if will_push and not push_verified:
                    await _validate_push_access(github_repo_for_agent, github_pat_for_agent)
                return
            if not repo_info.exists:
                raise HTTPException(
                    status_code=400,
                    detail=f"GitHub repository '{github_repo_for_agent}' not found or PAT does not have access. "
                           f"Verify the repository exists and the configured GitHub PAT has read access."
                )
            logger.info(f"Validated GitHub repo access: {github_repo_for_agent} (private={repo_info.private})")

            # If source_branch specified, validate the ref exists — a branch,
            # or (trinity#4165) a tag: `@ref` may pin a release, and GitHub's
            # branches API knows nothing of tags, so a 404 there is answered
            # by the tag ref before it is called missing.
            if config.source_branch and config.source_branch != repo_info.default_branch:
                try:
                    ref_resp = await gh_service._request(
                        "GET", f"/repos/{github_repo_for_agent}/branches/{config.source_branch}"
                    )
                    if ref_resp.status_code == 404:
                        ref_resp = await gh_service._request(
                            "GET", f"/repos/{github_repo_for_agent}/git/ref/tags/{config.source_branch}"
                        )
                    if ref_resp.status_code == 404:
                        raise HTTPException(
                            status_code=400,
                            detail=f"Branch or tag '{config.source_branch}' not found in repository "
                                   f"'{github_repo_for_agent}'. "
                                   f"Available default branch: '{repo_info.default_branch}'."
                        )
                except HTTPException:
                    raise
                except Exception as e:
                    logger.warning(f"Could not validate branch '{config.source_branch}': {e}")

            if will_push and not push_verified:
                await _validate_push_access(github_repo_for_agent, github_pat_for_agent)
    except HTTPException:
        raise
    except GitHubError as e:
        # abilityai/trinity#4284: a network error's text is httpx's, which
        # echoes a header-unsafe token. The log keeps it, masked.
        logger.warning(
            "GitHub repository access check failed for %s: %s",
            github_repo_for_agent, masked_traceback(e, github_pat_for_agent),
        )
        raise HTTPException(
            status_code=502,
            detail=(
                f"Failed to validate GitHub repository access "
                f"({github_error_words(type(e), getattr(e, 'status', None))})"
            ),
        )
    except Exception as e:
        # Log but don't block creation for transient network errors
        logger.warning(f"GitHub repo validation failed (non-blocking): {e}")


async def _validate_push_access(github_repo: str, github_pat: str) -> None:
    """#2107: refuse to create an auto-pushing agent whose token cannot push.
    A transient probe failure is logged and does not block (the PAT path's
    existing policy): it says nothing about the token."""
    outcome, detail = await git_service.probe_push_access(github_repo, github_pat)
    if outcome == "denied":
        raise HTTPException(
            status_code=400,
            detail=(
                f"The GitHub token can read '{github_repo}' but is not allowed to "
                f"push to it ({detail or 'push refused'}). This agent saves its "
                f"work to that repository automatically, so every sync would "
                f"fail. Give the token write access — for a fine-grained token, "
                f"Repository permissions → Contents: Read and write on "
                f"'{github_repo}'; for a classic token, the `repo` scope — or "
                f"create the agent in source mode (pull only)."
            ),
        )
    if outcome != "ok":
        logger.warning(
            "[#2107] could not verify push access to %s (%s); creating anyway",
            github_repo, outcome,
        )
    else:
        logger.info("[#2107] validated push access to %s", github_repo)


async def _reserve_git_instance(
    config: AgentConfig, current_user: User, github_repo_for_agent: str,
    via_app: bool = False,
) -> tuple[Optional[str], Optional[str]]:
    """S7 Layer 0 (#382): reserve the working branch atomically (writes the
    `agent_git_config` row that the except-block rolls back), then re-check the
    fork destination race and deterministically roll back the losing agent."""
    # Generate git sync instance ID and branch for Phase 7.
    # S7 Layer 0 (#382): reserve the working branch atomically —
    # probes the remote with `git ls-remote` and inserts the DB
    # row under the partial UNIQUE index so no two agents can end
    # up bound to the same (repo, branch). The row is written
    # here, before the container is created, so it must be rolled
    # back if anything in the rest of the flow fails (see the
    # `try: ... except: db.delete_git_config(...)` block below).
    git_instance_id, git_working_branch = (
        await git_service.reserve_and_generate_instance_id(
            agent_name=config.name,
            github_repo=github_repo_for_agent,
            source_branch=config.source_branch or "main",
            source_mode=config.source_mode,
            **({"via_token_provider": True} if via_app else {}),
        )
    )

    # trinity-enterprise#1279: the shared-repository check ran before this row
    # existed, so two creates at once can both have passed it. Each looks again
    # now that its own row is in: whichever inserted second sees the other and
    # is refused. Both are refused when the inserts overlap.
    if via_app and not config.source_mode and any(
        n != config.name
        for n in await asyncio.to_thread(
            db.get_git_config_agent_names_for_repo, github_repo_for_agent)
    ):
        try:
            await asyncio.to_thread(db.delete_git_config, config.name)
        except Exception as cleanup_exc:
            logger.warning(
                "app working branch: failed to roll back git config for %s: %s",
                config.name, cleanup_exc,
            )
        raise HTTPException(
            status_code=409,
            detail={
                "error": (
                    f"Another agent was created on {github_repo_for_agent} at "
                    f"the same time, so this one cannot have a working branch "
                    f"there. Retry. If the other agent now uses the repo, the new "
                    f"agent is pull-only."
                ),
                "code": "GITHUB_APP_SHARED_REPO",
            },
        )

    # trinity-enterprise#93: the destination-binding pre-check above is
    # check-then-act with the entire fork copy (minutes) in between,
    # and source-mode rows bypass the partial UNIQUE index — so two
    # concurrent creates to the same destination can both reach here.
    # Re-check now that our own row is inserted; losers (everyone but
    # the lexicographically-first agent name) roll back deterministically,
    # leaving exactly one winner.
    if config.fork_to_own:
        bound_now = db.get_git_config_agent_names_for_repo(github_repo_for_agent)
        if len(bound_now) > 1 and min(bound_now) != config.name:
            try:
                db.delete_git_config(config.name)
            except Exception as cleanup_exc:
                logger.warning(
                    "fork-to-own: failed to roll back git config for %s "
                    "after destination race: %s", config.name, cleanup_exc,
                )
            raise HTTPException(
                status_code=409,
                detail={
                    "error": _fork_destination_in_use_message(
                        github_repo_for_agent,
                        min(bound_now),
                        current_user.username,
                    ),
                    "code": "FORK_DESTINATION_IN_USE",
                },
            )
    return git_instance_id, git_working_branch


def _apply_template_runtime(config: AgentConfig, template_data) -> None:
    """Take the container's runtime and model from the template (#4723).

    Shared by the `local:` and the `github:` create paths. What the template
    declares wins over the request; what it does not declare leaves the
    request's value (or the default) in place. The `github:` branches check
    the result at once (`_check_runtime`), before the fork and the reservation;
    `create_agent_internal` checks it again for every path.
    """
    declared_type, declared_model = template_runtime(template_data)
    if declared_type is not None:
        config.runtime = declared_type
        # A template that names its runtime brings that runtime's credentials
        # too, so the platform-provider check below is not applied to it.
        config._runtime_from_template = True
    if declared_model is not None:
        config.runtime_model = declared_model


def _check_runtime(config: AgentConfig) -> None:
    """Refuse an unknown runtime or a runtime/model pair that cannot run (400),
    and store the runtime lowercased. Idempotent.

    #1187: `validate_runtime` accepts mixed case and does not normalize, while
    the `AGENT_RUNTIME` env var and the `trinity.agent-runtime` label are read
    by exact-case checks (startup.sh's Codex block, the Gemini key injection),
    so a template `runtime: Codex` would pass and then skip its setup.

    #2981: the pairing is checked after the lowercase, so a template
    `runtime: OpenCode` is checked and not skipped. OpenCode's `-m` takes
    `provider/model`; a bare id would otherwise fail inside the container long
    after creation reported success.
    """
    # trinity-enterprise#1383: neither the template nor the request named a
    # runtime, so the instance default decides (Claude Code until an admin
    # changes it). Written onto the config, so every later reader sees one value.
    # A ghost never takes a registered provider's derived default
    # (ent#1350): it gets the stored row or Claude Code, as before.
    if not config.runtime:
        config.runtime = runtime_catalog.get_default_runtime(
            derived=not getattr(config, "ephemeral", None))
    validate_runtime(config.runtime)
    config.runtime = config.runtime.lower()
    validate_runtime_model(config.runtime, config.runtime_model)
    # OpenCode chosen by the request or by the instance default runs on the
    # platform's provider. With none configured the create is refused by name
    # here, before any reservation, and is never created on Claude Code instead.
    # Absent reads as "not the template's", the stricter side: the check runs.
    if not getattr(config, "_runtime_from_template", False):
        # trinity-enterprise#1350: a create the managed model source will pay
        # for has its provider; asked for OpenCode only (inert with no provider).
        managed = config.runtime == "opencode" and model_source_provider.would_manage(
            config.name, config.runtime, config)
        runtime_catalog.require_ready(config.runtime, config.runtime_model, managed=managed)


def _resolve_local_template_dir(raw_name: str) -> Path:
    """Curated root first, then the deploy-local store (#950) — the single
    definition of "where does `local:<raw_name>` live".

    Every candidate is `_safe_local_template_path`-validated (regex barrier +
    `is_relative_to` barrier) before any filesystem access, so the returned path
    is proven to be inside one of `_LOCAL_TEMPLATE_ROOTS`.

    Extracted in #1900 so the THREE seams that must agree cannot drift: the
    resolver, the `/template` bind decision, and the credential-file stager.
    #1759 named the first two; the third existed and re-derived the directory
    from the template's own untrusted `name:` field instead of reusing this.
    """
    candidate = _safe_local_template_path(raw_name, _LOCAL_TEMPLATE_ROOTS[0])
    if not (candidate / "template.yaml").exists():
        candidate = _safe_local_template_path(raw_name, _LOCAL_TEMPLATE_ROOTS[1])
    return candidate


def _resolve_local_template(config: AgentConfig) -> tuple[dict, Optional[dict]]:
    """Load a `local:`-prefixed template's `template.yaml` (curated catalog then
    deploy-local store, #950). Mutates `config` runtime/type/resources/tools/
    mcp_servers fields. Returns `(template_data, template_shared_folders)`.

    Raises `HTTPException(404, UNKNOWN_LOCAL_TEMPLATE)` when the name resolves
    to no `template.yaml` under either root (#1793) — this previously returned
    an empty dict and the caller provisioned a templateless container.

    Raises `HTTPException(400, LOCAL_TEMPLATE_INVALID)` when the `template.yaml`
    exists but is unreadable, unparseable, or not a YAML mapping (#1759). That
    case reached the same observable outcome as an absent template — blank
    agent, HTTP 200 — through the broad `except Exception` below, so #1793 alone
    did not close it."""
    template_data: dict = {}
    template_shared_folders = None
    # Local template - strip "local:" prefix. Look in curated catalog
    # first (/agent-configs/templates), then in deploy-local writable
    # store (/data/deployed-templates) per #950. Each candidate path
    # is validated + resolved to prove it stays under the root before
    # any filesystem access (regex barrier + is_relative_to barrier).
    raw_name = config.template[6:]
    template_path = _resolve_local_template_dir(raw_name)

    template_yaml = template_path / "template.yaml"

    # The `if/else` shape (rather than an early-return guard) is deliberate and
    # load-bearing: dedenting this block moves the `.exists()` and `open()`
    # expressions onto new lines and re-fingerprints the `py/path-injection`
    # alerts already dismissed as false positives on dev. #1793 hit exactly this
    # and reverted its own guard-clause refactor for it. Add bands INSIDE the
    # block; do not flatten it.
    if template_yaml.exists():
        try:
            with open(template_yaml) as f:
                # ent#314: hardened parse — this is the create path for a
                # template that may have come from any public repo.
                template_data = load_template_yaml(f.read())
        except (OSError, yaml.YAMLError, HardenedYamlError) as e:
            # #1759: previously swallowed by the broad `except Exception:
            # logger.warning(...)` below, which produced the *identical*
            # observable outcome as an absent template — blank agent, HTTP 200 —
            # via a different line. #1793 closed the ABSENT case; this closes the
            # present-but-unreadable one. The parser error itself is deliberately
            # NOT echoed to the caller: it quotes the resolved file path and the
            # file's bytes.
            logger.warning("Unparseable template.yaml for %s: %s", config.template, e)
            raise HTTPException(
                status_code=400,
                detail={
                    "error": (
                        f"Local template {config.template!r} has an unreadable or "
                        f"malformed template.yaml. Fix the template, or list "
                        f"working templates with GET /api/templates."
                    ),
                    "code": "LOCAL_TEMPLATE_INVALID",
                },
            ) from e

        # `yaml.safe_load("")` returns None, and a scalar/list document returns a
        # non-dict. The LISTING path already rejects both
        # (`template_service._build_local_template`), so before #1759 the create
        # path was strictly *less* strict than the surface advertising the
        # template.
        if not isinstance(template_data, dict):
            raise HTTPException(
                status_code=400,
                detail={
                    "error": (
                        f"Local template {config.template!r} has an empty or "
                        f"malformed template.yaml (expected a YAML mapping). Fix "
                        f"the template, or list working templates with "
                        f"GET /api/templates."
                    ),
                    "code": "LOCAL_TEMPLATE_INVALID",
                },
            )

        # A malformed *field* (as opposed to a malformed file) still degrades
        # gracefully: `template_data` is a real dict here, so the agent does get
        # its template files and only some config mutations are skipped.
        # Unchanged pre-#1759 behaviour, deliberately left out of scope.
        try:
            # #2104: template.yaml `type:` stays parseable but is ignored —
            # the agent type taxonomy is retired (tags classify agents).
            config.resources = template_data.get("resources", config.resources)
            config.tools = template_data.get("tools", config.tools)
            # Read through the tolerant accessor rather than reaching straight
            # through the block. `creds.get("mcp_servers", {}).keys()` raises
            # AttributeError on a null / list / string `credentials:`, and the
            # broad `except` below then silently drops this template's `runtime:`
            # and `shared_folders:` config alongside the credential parse — one
            # malformed key costing the agent three unrelated ones.
            # (trinity-enterprise#128)
            mcp_servers = credential_mcp_server_names(template_data.get("credentials"))
            if mcp_servers:
                config.mcp_servers = mcp_servers
            # Multi-runtime support - extract runtime config from template
            _apply_template_runtime(config, template_data)
            # Phase 9.11: Extract shared folder config from template
            shared_folders_config = template_data.get("shared_folders", {})
            if shared_folders_config:
                template_shared_folders = {
                    "expose": shared_folders_config.get("expose", False),
                    "consume": shared_folders_config.get("consume", False)
                }
        except Exception as e:
            # Still broad and still non-fatal, deliberately: the file parsed, so
            # the agent DOES get its template files and only some `config`
            # mutations are skipped. Tightening this to a 400 would reject
            # templates that deploy successfully today — beyond #1759's ACs. But
            # the mutations above run in order, so a raise part-way through
            # leaves a PARTIALLY applied template (e.g. `credentials: "a string"`
            # applies type/resources/tools, then silently skips
            # mcp_servers/runtime/shared_folders). Name the template and the
            # agent: the old message carried neither, leaving an operator nothing
            # to grep when the resulting agent is subtly wrong.
            logger.warning(
                "Template %r for agent %r: field-level config only partially "
                "applied (agent still created): %s",
                config.template,
                config.name,
                e,
            )
    else:
        # #1793: an unresolvable `local:` template must fail before any side
        # effect. Falling through with an empty `template_data` provisioned a
        # running container with no CLAUDE.md, no template.yaml and no skills —
        # an empty shell reported to the caller as a normal 200 creation. The
        # `github:` path already fails fast on an unknown repo; this matches it.
        #
        # ONE message regardless of which root missed, and no resolved path in
        # it: deploy-local templates (#950) are named after AGENT names, so a
        # root-distinguishing or path-echoing error would let a creator-role
        # caller probe whether another user's deploy-local agent exists (#186
        # enumeration discipline).
        raise HTTPException(
            status_code=404,
            detail={
                "error": (
                    f"Local template {raw_name!r} was not found. Check the id "
                    f"against GET /api/templates — note that hidden templates "
                    f"are omitted from that listing but remain creatable by id. "
                    f"To create an agent with no template at all, omit the "
                    f"'template' field."
                ),
                "code": "UNKNOWN_LOCAL_TEMPLATE",
            },
        )
    return template_data, template_shared_folders


async def _resolve_template(
    config: AgentConfig,
    current_user: User,
    allow_unforked_pull_only: bool = False,
) -> _TemplateResolution:
    """Dispatch template resolution (github incl. fork | local | none) and return
    the set-once `_TemplateResolution`. The whole github phase — including the
    real fork-to-own GitHub write — stays here, BEFORE the caller's docker
    try-block, so its structured 4xx errors are not flattened to a 500."""
    tr = _TemplateResolution()

    # trinity-enterprise#93: fork-to-own only makes sense for a github:
    # template (there must be a source repo to copy). Reject early and loud.
    if config.fork_to_own and not (config.template or "").startswith("github:"):
        raise HTTPException(
            status_code=400,
            detail={
                "error": "fork_to_own requires a 'github:owner/repo' template.",
                "code": "FORK_REQUIRES_GITHUB_TEMPLATE",
            },
        )

    # trinity-enterprise#15: import-intent intake gates, all pre-side-effect.
    if config.import_intent:
        if not (config.template or "").startswith("github:"):
            raise HTTPException(
                status_code=400,
                detail={
                    "error": (
                        "import_intent requires a 'github:owner/repo' template "
                        "— fork/copy/clone are meaningless without a source repo."
                    ),
                    "code": "INTENT_REQUIRES_GITHUB_TEMPLATE",
                },
            )
        if config.import_intent == "fork" and not config.fork_to_own:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": (
                        "import_intent 'fork' needs the fork_to_own block "
                        "(destination_repo + github_pat) — the fork is created "
                        "in YOUR account."
                    ),
                    "code": "FORK_PARAMS_REQUIRED",
                },
            )
        if config.import_intent == "copy" and config.ephemeral:
            # Ghosts are volume-less by invariant (ent#69) and the snapshot
            # lives on the workspace volume — the combination would boot a
            # green blank ghost and strand the populated volume (review F2).
            raise HTTPException(
                status_code=400,
                detail={
                    "error": (
                        "import_intent 'copy' cannot be combined with "
                        "ephemeral — a snapshot needs the durable workspace "
                        "volume that ghost agents deliberately do not mount."
                    ),
                    "code": "COPY_EPHEMERAL_UNSUPPORTED",
                },
            )
        if config.import_intent in ("copy", "clone") and config.fork_to_own:
            # A stray fork block with an explicit non-fork intent would
            # otherwise silently create a GitHub repo (fork_to_own triggers on
            # block presence alone) — refuse the contradiction by name.
            raise HTTPException(
                status_code=400,
                detail={
                    "error": (
                        f"import_intent '{config.import_intent}' contradicts "
                        f"the fork_to_own block — remove one of them."
                    ),
                    "code": "INTENT_FORK_BLOCK_CONFLICT",
                },
            )

    # Load template configuration
    if config.template:
        # #843: reject template strings that don't start with a known
        # scheme. Pre-fix, an unprefixed name (e.g. "dd-compliance"
        # instead of "local:dd-compliance") fell through every
        # branch of the dispatch and silently produced a blank agent
        # — same return code as success, no log warning, the operator
        # only noticed when the agent had no template.yaml. Reject
        # explicitly so the failure is loud.
        if not (
            config.template.startswith("github:")
            or config.template.startswith("local:")
        ):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Template '{config.template}' must start with "
                    f"'local:' (for templates under config/agent-templates/) "
                    f"or 'github:' (for GitHub-hosted templates). "
                    f"Example: 'local:{config.template}' or 'github:owner/repo'."
                ),
            )
        if config.template.startswith("github:"):
            template_lookup, repo_path, url_branch = _parse_github_ref(config)

            if config.import_intent == "copy":
                # trinity-enterprise#15: backend-materialized snapshot. The
                # staged clone IS the reachability check (same transport class
                # as ent#123's probe); the tokenless source-mode gate is
                # deliberately NOT run — that 400 protects boot-time push, and
                # copy never pushes. `github_repo_for_agent` stays None so the
                # container gets no GitHub env, no git-config row is reserved,
                # and the PAT-persist site below never fires.
                # #4671: a network read on a cache miss, so off the event loop.
                gh_template = await asyncio.to_thread(get_github_template, template_lookup)
                if (gh_template or {}).get("fork_to_own") == "required":
                    raise HTTPException(
                        status_code=400,
                        detail={
                            "error": (
                                "This template requires fork-to-own creation "
                                "— use import_intent 'fork' with a "
                                "fork_to_own block."
                            ),
                            "code": "FORK_TO_OWN_REQUIRED",
                        },
                    )
                if gh_template:
                    # Catalog parity with `_resolve_github_repo_and_pat`: the
                    # catalog id maps to its declared repo, and the template's
                    # resource/MCP defaults still apply to the snapshot agent.
                    copy_repo = gh_template["github_repo"]
                    config.resources = gh_template.get("resources", config.resources)
                    config.mcp_servers = gh_template.get("mcp_servers", config.mcp_servers)
                else:
                    if "/" not in repo_path:
                        raise HTTPException(
                            status_code=400,
                            detail="Invalid GitHub template format. Use: github:owner/repo or github:owner/repo@branch",
                        )
                    copy_repo = repo_path
                copy_pat, _copy_tier = await _create_time_token(
                    copy_repo, current_user.id
                )
                # GIT-002 parity with startup.sh (`-b` only when ≠ "main"):
                # the default "main" means "the repo's default branch".
                copy_branch = (
                    config.source_branch
                    if config.source_branch and config.source_branch != "main"
                    else None
                )
                tr.copy_snapshot = await snapshot_import.stage_github_snapshot(
                    copy_repo,
                    copy_branch,
                    copy_pat or None,
                )
                tr.declared_schedules = _declared_schedules_for_snapshot(
                    tr.copy_snapshot
                )
                tr.declared_plugins = _declared_plugins_for_snapshot(
                    tr.copy_snapshot
                )
                tr.declared_metrics = _declared_metrics_for_snapshot(
                    tr.copy_snapshot
                )
                tr.declared_library_skills = _declared_library_skills_for_snapshot(
                    tr.copy_snapshot
                )
                # #4723: a copy of a `github:` source is a `github:` create too.
                _snapshot_template = _template_for_snapshot(tr.copy_snapshot)
                tr.declared_model = agent_model_seed.declared_model(_snapshot_template)
                tr.declared_run_limits = _template_run_limits(_snapshot_template)  # ent#1512
                _apply_template_runtime(config, _snapshot_template)
                _check_runtime(config)
                return tr

            _app = await _create_time_token(
                (get_github_template(template_lookup) or {}).get("github_repo")
                or repo_path,
                current_user.id,
            ) if github_token_provider.has_provider() and not config.fork_to_own else ("", "none")
            # Fork-to-own acts as the person and is PAT-only; a failed app
            # lookup must not block it.
            (
                gh_template,
                tr.github_repo_for_agent,
                tr.github_pat_for_agent,
                tr.github_pat_tier,
            ) = await asyncio.to_thread(
                # #4671: reads the template from GitHub on a cache miss (227 ms
                # measured on the event loop), so it runs in a thread.
                _resolve_github_repo_and_pat,
                config, current_user, template_lookup, repo_path,
                # trinity-enterprise#1279: the app tier needs an await, so it
                # is resolved here for the repo the template names and handed
                # in only when it answered. Every other answer is the PAT
                # ladder the function resolves itself.
                **({"resolved": _app} if _app[1] == "app" else {}),
            )
            # Read the SOURCE template's declarations here, before
            # `_apply_fork_to_own` swaps in the user's fork + PAT: this pairing
            # (source repo, PAT resolved to read it) is the one that can
            # actually see a private template. ONE read feeds both consumers —
            # ent#89's schedules and ent#14's fork gate (which used to decide
            # from the catalog cache instead; see `_apply_fork_to_own`).
            read = await _read_source_template(
                tr.github_repo_for_agent, tr.github_pat_for_agent, url_branch,
                tier=tr.github_pat_tier, owner_id=current_user.id,
            )
            source_metadata, source_metadata_reason = read.metadata, read.reason
            # #3725: identity follows the read — but ONLY away from a token
            # GitHub answered 401 (dead/revoked): it would 502 one step later
            # in `_validate_github_access`, so keeping it guarantees a failed
            # create. A 403 (rate limit, SSO) or an outage keeps the token: the
            # same-token git re-check in `_validate_github_access` decides. The
            # swap is never persisted (the per-agent persist site keys on
            # `fork`/`per_user`) and never happens on the fork path, which owns
            # its identity and reports a stale saved token itself.
            rejected_tier = None
            if (
                not config.fork_to_own
                and read.read_tier is not None
                and read.read_tier != tr.github_pat_tier
                and (read.preferred_reason or "").startswith("HTTP 401")
            ):
                rejected_tier = tr.github_pat_tier
                tr.github_pat_for_agent = read.read_pat or None
                tr.github_pat_tier = (
                    "none" if read.read_tier == "anonymous" else read.read_tier
                )
                logger.warning(
                    "[#3725] github template %s for %s: %s was rejected "
                    "(HTTP 401); using %s for this create (not persisted). "
                    "Attempts: %s",
                    _sanitize_for_warning(tr.github_repo_for_agent),
                    _sanitize_for_warning(config.name or ""),
                    _TIER_LABELS.get(rejected_tier, rejected_tier),
                    _TIER_LABELS.get(tr.github_pat_tier, tr.github_pat_tier),
                    "; ".join(f"{a['tier']}: {a['status']}" for a in read.attempts),
                )
                # The tokenless admission re-runs AFTER the swap: bidirectional
                # with only the credential-free path left answers the ent#123
                # 400, naming the token that was rejected — never a silently
                # pull-only agent under an identity the user did not choose.
                if not tr.github_pat_for_agent:
                    _gate_tokenless_request(
                        config, "", rejected_tier=rejected_tier
                    )
            tr.declared_schedules = normalize_declared_schedules(
                source_metadata.get("schedules")
            )
            tr.declared_plugins = normalize_declared_plugins(
                source_metadata.get("plugins")
            )
            tr.declared_metrics = metric_registry.declared_metrics_from_template(
                source_metadata
            )
            tr.declared_library_skills = normalize_declared_library_skills(
                source_metadata.get("library_skills")
            )
            tr.declared_model = agent_model_seed.declared_model(source_metadata)
            tr.declared_run_limits = _template_run_limits(source_metadata)  # ent#1512
            # #4723: the container's runtime and model, from the same read. A
            # `github:` create used to set neither, so a Gemini, Codex or
            # OpenCode template got a Claude Code container, and a Claude one
            # chatted on the CLI default while its backend turns ran on the
            # declared model. An unreadable template is `{}` here and declares
            # nothing, so both stay as they were.
            _apply_template_runtime(config, source_metadata)
            # Checked now, not only once the template is resolved: the fork
            # and the `agent_git_config` reservation come next, and a 400
            # raised after them is before the rollback handles exist. A typo
            # in the template's runtime would leave the reserved row behind
            # and fail the next create under that name.
            _check_runtime(config)
            (
                tr.github_repo_for_agent,
                tr.github_pat_for_agent,
                tr.github_pat_tier,
                tr.fork_upstream_repo,
            ) = await _apply_fork_to_own(
                config,
                current_user,
                gh_template,
                tr.github_repo_for_agent,
                tr.github_pat_for_agent,
                tr.github_pat_tier,
                url_branch,
                source_metadata=source_metadata,
                source_metadata_reason=source_metadata_reason,
                allow_unforked_pull_only=allow_unforked_pull_only,
                attempts=read.attempts,
            )
            # trinity-enterprise#705: agent vs deployment decides the git mode —
            # BEFORE validation and branch reservation, which both read it.
            tr.git_mode_decision = await _apply_agent_kind_default(
                config, tr.github_repo_for_agent, tr.github_pat_for_agent,
                tr.fork_upstream_repo, github_pat_tier=tr.github_pat_tier,
                # #3545: `gh_template` is truthy for every `github:` repo.
                catalog_template=is_catalog_github_template(repo_path),
            )
            logger.info(
                f"[ent#705] git mode for {config.name}: "
                f"{'source (pull-only)' if tr.git_mode_decision['source_mode'] else 'working branch'}"
                f" — {tr.git_mode_decision['reason']}"
            )
            # #2107 / trinity-enterprise#704: does this agent auto-push? The
            # single predicate the container env is baked from — reported as
            # `git_mode.pushes`, because `source_mode` alone cannot say it
            # (fork-to-own is source-mode AND pushes to its own fork).
            will_push = bool(git_service._git_auto_sync_baked(
                config, tr.github_repo_for_agent,
                tr.github_pat_for_agent, tr.fork_upstream_repo,
            ))
            tr.git_mode_decision["pushes"] = will_push
            # #3725: the identity tier this create actually used, and the one
            # it set aside, ride the create response beside the git mode.
            tr.git_mode_decision["token_tier"] = tr.github_pat_tier
            if rejected_tier:
                tr.git_mode_decision["rejected_token_tier"] = rejected_tier
            # Validate PAT has access to the repository before creating container
            # This prevents silent clone failures in startup.sh (#218)
            await _validate_github_access(
                config, tr.github_repo_for_agent, tr.github_pat_for_agent,
                push_verified=bool(tr.git_mode_decision.get("push_verified")),
                # #2107: the agents that will auto-push must be able to push.
                will_push=will_push,
            )
            tr.git_instance_id, tr.git_working_branch = await _reserve_git_instance(
                config, current_user, tr.github_repo_for_agent,
                **({"via_app": True} if tr.github_pat_tier == "app" else {}),
            )
            # ent#1173 (AC-2): try to fetch a bundled avatar from the template
            # repo. Best-effort — a missing file or fetch failure does not
            # block creation; the agent gets an AI-generated avatar later.
            if not config.ephemeral:
                for _avatar_fname in _BUNDLED_AVATAR_NAMES:
                    try:
                        _avatar_bytes = await asyncio.to_thread(
                            _fetch_github_file_bytes, tr.github_repo_for_agent,
                            tr.github_pat_for_agent, url_branch, _avatar_fname,
                            _BUNDLED_AVATAR_MAX_BYTES,
                        )
                    except Exception as _e:
                        logger.debug("[AVATAR-003] could not fetch %s from %s: %s",
                                     _avatar_fname, tr.github_repo_for_agent, _e)
                        _avatar_bytes = None
                    if _avatar_bytes:
                        tr.bundled_avatar_bytes = _avatar_bytes
                        _declared_prompt = (source_metadata or {}).get("avatar_prompt")
                        if isinstance(_declared_prompt, str) and _declared_prompt.strip():
                            tr.bundled_avatar_prompt = _declared_prompt.strip()
                        break
        elif config.template.startswith("local:"):
            tr.template_data, tr.template_shared_folders = _resolve_local_template(config)
            # Same normalizer as the `github:` branch above — symmetric by
            # construction, so neither source can quietly diverge.
            tr.declared_schedules = normalize_declared_schedules(
                tr.template_data.get("schedules")
            )
            tr.declared_plugins = normalize_declared_plugins(
                tr.template_data.get("plugins")
            )
            tr.declared_metrics = metric_registry.declared_metrics_from_template(
                tr.template_data
            )
            tr.declared_library_skills = normalize_declared_library_skills(
                tr.template_data.get("library_skills")
            )
            tr.declared_model = agent_model_seed.declared_model(tr.template_data)
            tr.declared_run_limits = _template_run_limits(tr.template_data)  # ent#1512
    return tr


def _apply_memory_ceiling(config: AgentConfig, ceiling: str) -> None:
    """Cap ``config.resources['memory']`` at ``ceiling`` (trinity-enterprise#1416).

    Runs after the template's resources are applied and before
    `_stage_config_files` normalizes and writes them, so the config file,
    labels and container limit all carry the capped value. A smaller
    declared limit is kept. An invalid declared value is left for the
    normalizer's named 400. A fresh dict is assigned, never an in-place
    write: `config.resources` may be the template catalog's own dict.
    """
    try:
        cap = normalize_memory(ceiling, ceiling)
        current = normalize_memory(
            (config.resources or {}).get("memory"), _get_default_resource("memory")
        )
    except ValueError:
        return
    if VALID_MEMORY.index(current) > VALID_MEMORY.index(cap):
        config.resources = {**(config.resources or {}), "memory": cap}


def _check_custom_instructions(config: AgentConfig) -> None:
    """#4890: refuse instructions that cannot reach the agent's CLAUDE.md.

    Blank text is treated as none. A `github:` agent that stays git-synced
    (clone, fork) is refused with a named 422: its CLAUDE.md is a tracked file
    of the repository, so writing into it would be pushed upstream by an
    auto-syncing agent or collide with the next pull. A `copy` import has no
    git tie and takes them like any other workspace; the refusal says that a
    copy is cut off from the repository, and does not offer it to an
    ephemeral agent, which cannot be a copy.
    """
    text = config.custom_instructions
    if not isinstance(text, str):
        return
    if not text.strip():
        config.custom_instructions = None
        return
    template = config.template
    if isinstance(template, str) and template.startswith("github:") and config.import_intent != "copy":
        reason = (
            "custom_instructions cannot be applied to an agent that stays "
            "git-synced with its repository: its CLAUDE.md belongs to the "
            "repository. Put the instructions in the repository's CLAUDE.md"
        )
        if config.ephemeral:
            # A copy import cannot be ephemeral, so offering it here would only
            # lead to a second refusal.
            remedy = ", or create the helper without them."
        else:
            remedy = (
                ", or create with import_intent='copy'. A copy takes the "
                "repository's files once and cuts the agent off from the "
                "repository for good: it never pulls from it again."
            )
        raise HTTPException(
            status_code=422,
            detail={"error": reason + remedy, "code": "CUSTOM_INSTRUCTIONS_NOT_APPLICABLE"},
        )


def _stage_config_files(
    config: AgentConfig, template_data: dict,
    github_template_path: Optional[Union[Path, str]]
) -> tuple[Path, Path, Optional[dict], Optional[dict]]:
    """CRED-002: write the agent-config.yaml + empty credentials.json + template
    cred files under /tmp and compute the template/cred bind specs. Also
    normalizes + writes back the resource fields (#1197) so container labels +
    limits use canonical values. Returns
    `(config_path, credentials_path, template_volume, cred_files_volume)`."""
    # #1900: hand `generate_credential_files` the directory we ALREADY validated
    # rather than letting it re-derive one from the template's untrusted `name:`
    # field (a traversal into any readable `.mcp.json`). This is the same
    # `_safe_local_template_path`-validated ladder the `/template` bind decision
    # below uses, so all three seams agree by construction (#1759).
    local_template_base = None
    if config.template and config.template.startswith("local:"):
        # Cannot newly raise: `_resolve_local_template` already ran this exact
        # `raw_name` through the same barrier before `template_data` could be
        # non-empty, and a templateless agent has a falsy `config.template`.
        local_template_base = _resolve_local_template_dir(config.template[6:])

    generated_files = {}
    if template_data:
        # Generate empty credential files structure from template
        try:
            generated_files = generate_credential_files(
                template_data, {}, config.name,
                # `github_template_path` first so the field's eventual revival
                # wins; it has zero writers today (#1900 follow-up).
                template_base_path=github_template_path or local_template_base
            )
        except CredentialDeclarationError as e:
            # Invariant #1: the service raises an HTTP-free domain error and
            # this, its only caller, maps it 1:1. A named 400 beats both of the
            # alternatives it replaces — an uncaught TypeError (500) and a
            # silently corrupt `.env`. (trinity-enterprise#128)
            raise HTTPException(
                status_code=400,
                detail={
                    "error": str(e),
                    "code": "INVALID_CREDENTIAL_DECLARATION",
                },
            )

    # All three are proven inside the staging root before the first write.
    cred_files_dir = _staging_path(f"agent-{config.name}-creds")
    config_path = _staging_path(f"agent-{config.name}.yaml")
    credentials_path = _staging_path(f"agent-{config.name}-credentials.json")
    cred_files_dir.mkdir(exist_ok=True)

    # Write template-generated files (.env, .mcp.json, etc.)
    for filepath, content in generated_files.items():
        file_path = _safe_cred_file_path(filepath, cred_files_dir)
        file_path.parent.mkdir(parents=True, exist_ok=True)
        with open(file_path, "w") as f:
            f.write(content)

    agent_config = {
        "agent": {
            "base_image": config.base_image,
            "resources": config.resources,
            "tools": config.tools,
            "mcp_servers": config.mcp_servers,
            "custom_instructions": config.custom_instructions,
            "credentials": {}  # CRED-002: Credentials injected after creation
        }
    }

    with open(config_path, "w") as f:
        yaml.dump(agent_config, f)

    with open(credentials_path, "w") as f:
        json.dump({}, f)  # CRED-002: Empty credentials, injected after creation

    template_volume = None
    cred_files_volume = None
    if config.template:
        if config.template.startswith("github:"):
            pass  # Agent clones at startup
        elif config.template.startswith("local:"):
            # Local template - strip "local:" prefix for path resolution.
            # Curated templates (under /agent-configs/templates) bind their
            # host path to /template; the agent's startup.sh copies it to
            # /home/developer on first boot. Deploy-local templates (under
            # /data/deployed-templates) do NOT bind here — deploy.py has
            # already pre-populated the agent's workspace volume directly
            # via put_archive (#950). The bind-mount transport relied on
            # backend's /data and the agent's host bind resolving to the
            # same host path, which was true in prod compose (host bind)
            # but not in dev compose (named volume).
            raw_name = config.template[6:]
            curated_path = _safe_local_template_path(
                raw_name, _LOCAL_TEMPLATE_ROOTS[0]
            )
            if curated_path.exists():
                # `or`, NOT `os.getenv(key, default)` (#1759): an EMPTY
                # HOST_TEMPLATES_PATH made `Path("") / name` collapse to the
                # bare name, which Docker reads as a NAMED VOLUME — an empty
                # one mounted at /template, i.e. a silently blank template.
                # That is this issue's bug class, one seam over.
                host_templates_base = (
                    os.getenv("HOST_TEMPLATES_PATH") or _default_host_templates_base()
                )
                # raw_name already validated by _safe_local_template_path; the
                # join here is on a value that survived the regex + resolve
                # barriers above, so the bind source can't traverse out.
                host_template_path = Path(host_templates_base) / curated_path.name
                template_volume = {str(host_template_path): {'bind': '/template', 'mode': 'ro'}}

        if generated_files:
            cred_files_volume = {str(cred_files_dir): {'bind': '/generated-creds', 'mode': 'ro'}}

    # #1197: validate/normalize template resource fields against the allowed
    # set BEFORE any side effects (MCP key, subscription, container). A
    # Kubernetes-style `cpu: "0.5"` / `memory: "512Mi"` from a source repo's
    # template.yaml used to reach the raw `int(cpu)` at container-create and
    # abort with an opaque ValueError — leaving an orphaned mcp_api_keys row.
    # Fail fast here with an actionable 400 instead, and write the canonical
    # values back so the container labels + limits use them.
    if config.resources is None:
        config.resources = {}
    try:
        config.resources['cpu'] = normalize_cpu(
            config.resources.get('cpu'), _get_default_resource('cpu')
        )
        config.resources['memory'] = normalize_memory(
            config.resources.get('memory'), _get_default_resource('memory')
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    return config_path, credentials_path, template_volume, cred_files_volume


def _build_base_env(config: AgentConfig) -> dict:
    """Base container env (name/type/creds/runtime/#1098 TMPDIR) plus the #1369
    stall-watchdog ceiling and GUARD-001 guardrails overrides."""
    env_vars = {
        'AGENT_NAME': config.name,
        'CREDENTIALS_FILE': '/config/credentials.json',
        'ANTHROPIC_API_KEY': get_anthropic_api_key(),
        # trinity-enterprise#1168: no sshd until an admin asks for one — the
        # grant endpoint starts it on demand (ssh_service.ensure_sshd_running).
        'ENABLE_SSH': 'false',
        'ENABLE_AGENT_UI': 'true',
        'AGENT_SERVER_PORT': '8000',
        'TEMPLATE_NAME': config.template if config.template else '',
        # Multi-runtime support
        'AGENT_RUNTIME': config.runtime or 'claude-code',
        'AGENT_RUNTIME_MODEL': config.runtime_model or '',
        # #1098: redirect scratch (pip/npm/build, ML wheels) off the 100 MB
        # noexec /tmp tmpfs onto the disk-backed, exec-capable home volume.
        # The dir is created at container start by startup.sh.
        'TMPDIR': AGENT_DEFAULT_TMPDIR,
    }

    # Abilityai/lilu#653: the platform OpenCode provider tier (OpenRouter key,
    # default Ollama base URL) — `runtime == opencode` only; a no-op otherwise.
    apply_opencode_provider_env(env_vars, config.runtime, config.name)

    # #1369: operator-configurable headless per-tool stall-watchdog ceiling.
    # Only propagate when the backend env sets it — an unset value leaves the
    # agent-side default (1800s). Baked at create like AGENT_TMP_SIZE; existing
    # agents pick up a change on their next recreate (not a plain restart).
    _stall_limit = (os.getenv('AGENT_TOOL_STALL_LIMIT_S') or '').strip()
    if _stall_limit:
        env_vars['AGENT_TOOL_STALL_LIMIT_S'] = _stall_limit

    # #2127: operator-configurable headless early-finalize idle ceiling. Same
    # propagation idiom as the stall limit above — unset leaves the agent-side
    # default (300s). This is the documented escape hatch for the known bound
    # that agents with an execution timeout under the ceiling lose #970's early
    # finalize, so it has to actually be settable end to end.
    _idle_finalize = (os.getenv('AGENT_IDLE_FINALIZE_S') or '').strip()
    if _idle_finalize:
        env_vars['AGENT_IDLE_FINALIZE_S'] = _idle_finalize

    # GUARD-001: per-agent guardrails overrides (empty by default; baseline
    # is always applied inside the container).
    _guardrails = db.get_guardrails_config(config.name)
    # trinity-enterprise#1512: a new agent has no row yet; its declared run
    # limits are baked here and stored by `_store_declared_run_limits`, so the
    # first start already runs with them (and the drift check agrees).
    if not _guardrails and config.run_limits:
        _guardrails = dict(config.run_limits)
    # trinity-enterprise#1597: a managed source's denied tools join the deny
    # list the container is built with; nothing is stored.
    _guardrails = model_source_provider.container_guardrails(config.name, config.runtime, _guardrails)
    if _guardrails:
        import json as _json
        env_vars['AGENT_GUARDRAILS'] = _json.dumps(_guardrails)

    return env_vars


def _apply_subscription_env(config: AgentConfig, env_vars: dict) -> Optional[str]:
    """#74: auto-assign a Claude subscription (Claude runtimes only) — since
    #2409 the one with the most headroom, load-balance order among unranked.
    Sets `CLAUDE_CODE_OAUTH_TOKEN` and pops `ANTHROPIC_API_KEY` on success.
    Returns the assigned subscription id (None when skipped)."""
    # Auto-assign subscription — #74 (headroom-ranked since #2409).
    # Subscriptions are Claude-OAuth tokens (CLAUDE_CODE_OAUTH_TOKEN) and apply
    # ONLY to the Claude Code runtime. Non-Claude runtimes (Gemini, Codex) bring
    # their own credentials via .env (CRED-002), so skip the assign entirely —
    # otherwise a Codex agent would get a persisted subscription_id
    # (has_subscription=True) and a spurious Claude token injected on every
    # create/recreate (#1187 decision 7).
    auto_assigned_subscription_id = None
    if is_claude_runtime(config.runtime):
        try:
            # #2409: filter (db) → rank by cached headroom → first decryptable
            # token, in the subscription service. Lazy import — this module's
            # creation harnesses stub `services.*` selectively at load.
            from services.subscription_service import select_subscription_for_new_agent
            least_used = select_subscription_for_new_agent()
            if least_used:
                token = db.get_subscription_token(least_used.id)
                if token:
                    env_vars['CLAUDE_CODE_OAUTH_TOKEN'] = token
                    env_vars.pop('ANTHROPIC_API_KEY', None)
                    auto_assigned_subscription_id = least_used.id
                    logger.info(f"Auto-assigned subscription '{least_used.name}' to agent {config.name}")
                else:
                    logger.warning(f"Failed to decrypt subscription '{least_used.name}' token, using platform API key")
        except Exception as e:
            logger.warning(f"Subscription auto-assign failed for {config.name}: {e}")
    else:
        logger.info(
            f"Skipping subscription auto-assign for agent {config.name} "
            f"(runtime={(config.runtime or 'claude-code')!r} is non-Claude — uses its own .env credentials)"
        )
    return auto_assigned_subscription_id


def _apply_gemini_and_otel_env(config: AgentConfig, env_vars: dict) -> None:
    """Inject GEMINI_API_KEY for Gemini runtimes and the (default-on) Claude Code
    OpenTelemetry export vars."""
    # Add Google API key if using Gemini runtime
    # Gemini CLI expects GEMINI_API_KEY environment variable
    if config.runtime == 'gemini-cli' or config.runtime == 'gemini':
        # ent#582: the saved Settings key first, then GEMINI_API_KEY/GOOGLE_API_KEY
        # env — the resolver every other Gemini reader uses. Lazy: the creation
        # harnesses stub `services.*` selectively at load. #5118: one writer,
        # shared with the rebuild of an agent that has no container left.
        from services.settings_service import apply_gemini_api_key_env
        apply_gemini_api_key_env(env_vars, config.runtime)

    # OpenTelemetry Configuration (enabled by default)
    # Claude Code has built-in OTel support - these vars enable metrics export
    if os.getenv('OTEL_ENABLED', '1') == '1':
        env_vars['CLAUDE_CODE_ENABLE_TELEMETRY'] = '1'
        env_vars['OTEL_METRICS_EXPORTER'] = os.getenv('OTEL_METRICS_EXPORTER', 'otlp')
        env_vars['OTEL_LOGS_EXPORTER'] = os.getenv('OTEL_LOGS_EXPORTER', 'otlp')
        env_vars['OTEL_EXPORTER_OTLP_PROTOCOL'] = os.getenv('OTEL_EXPORTER_OTLP_PROTOCOL', 'grpc')
        env_vars['OTEL_EXPORTER_OTLP_ENDPOINT'] = os.getenv('OTEL_COLLECTOR_ENDPOINT', 'http://trinity-otel-collector:4317')
        env_vars['OTEL_METRIC_EXPORT_INTERVAL'] = os.getenv('OTEL_METRIC_EXPORT_INTERVAL', '60000')
        # #3106: the OTEL_* env above is Claude Code's. FastAPI >= 0.142 reads the same
        # names to auto-configure the agent server itself, refuses grpc, and the server
        # exits on boot. Claude Code does not read this flag, so its metrics still flow.
        env_vars['OTEL_SDK_DISABLED'] = 'true'


def _apply_mcp_and_auth_env(
    config: AgentConfig, env_vars: dict, agent_mcp_key, trinity_mcp_url: str
) -> None:
    """Inject the Trinity MCP creds + heartbeat backend URL (#307, gated on the
    MCP key) and the unconditional per-agent in-container auth token (#1159)."""
    # Phase: Agent-to-Agent Collaboration - Inject Trinity MCP credentials
    if agent_mcp_key:
        env_vars['TRINITY_MCP_URL'] = trinity_mcp_url
        env_vars['TRINITY_MCP_API_KEY'] = agent_mcp_key.api_key
        # RELIABILITY-004 / #307: backend base URL for the liveness heartbeat
        # loop. The agent authenticates the beat with the MCP key injected
        # above (Option B — no master internal secret in agents); the agent
        # heartbeat is gated on both this URL and the MCP key being present.
        env_vars['TRINITY_BACKEND_URL'] = os.getenv('TRINITY_BACKEND_URL', 'http://backend:8000')

    # #1159: per-agent in-container auth token. Derived from the stable master
    # (AGENT_AUTH_SECRET); the agent middleware verifies it on every inbound
    # call. Unconditional (NOT gated on the MCP key) so even MCP-less agents are
    # protected; recomputed identically on recreate (lifecycle.py) and checked
    # by check_agent_auth_token_env_matches so a rename re-derives under the new
    # name. Raises if AGENT_AUTH_SECRET is unset — fail-closed, never tokenless.
    env_vars['TRINITY_AGENT_AUTH_TOKEN'] = derive_agent_token(config.name)


def _apply_github_env(
    config: AgentConfig,
    env_vars: dict,
    github_repo_for_agent: Optional[str],
    github_pat_for_agent: Optional[str],
    fork_upstream_repo: Optional[str],
    git_working_branch: Optional[str],
    token_broker: bool = False,
) -> None:
    """Bake the GitHub sync env (#1574/#93/#389) for a GitHub-native agent —
    repo/PAT/gh-CLI tokens, upstream remote, auto-sync heartbeat flag, and
    source-vs-working-branch mode. ent#123: a tokenless agent (anonymous
    public-template clone) gets repo + sync flags but NO token vars."""
    if github_repo_for_agent:
        env_vars['GITHUB_REPO'] = github_repo_for_agent
        if token_broker:
            # trinity-enterprise#1278: no token is baked. The credential
            # helper fetches a short-lived one per git operation.
            env_vars[github_token_provider.BROKER_ENV] = '1'
        elif github_pat_for_agent and not github_pat_for_agent.startswith("ghs_"):
            # trinity-enterprise#1279: a `ghs_` installation token expires
            # within the hour and is never baked; tier "app" always runs in
            # broker mode (create_agent_internal refuses otherwise).
            env_vars['GITHUB_PAT'] = github_pat_for_agent
            # #1574: the SAME managed token also authenticates the `gh` CLI
            # and the REST API (which read GH_TOKEN/GITHUB_TOKEN), not just
            # git. Gated identically to GITHUB_PAT — never set for a
            # tokenless agent.
            env_vars['GH_TOKEN'] = github_pat_for_agent
            env_vars['GITHUB_TOKEN'] = github_pat_for_agent
        # Phase 7: Enable git sync for GitHub-native agents (tokenless
        # included — the .git dir is what makes pull-only updates work)
        env_vars['GIT_SYNC_ENABLED'] = 'true'
        # Dev/self-host: propagate optional git base-URL override to agent container
        _git_base = os.getenv('TRINITY_GIT_BASE_URL')
        if _git_base:
            env_vars['TRINITY_GIT_BASE_URL'] = _git_base

        # trinity-enterprise#93: startup.sh adds a credential-less `upstream`
        # remote so `git pull upstream <branch>` adopts template updates.
        if fork_upstream_repo:
            env_vars['GIT_UPSTREAM_REPO'] = fork_upstream_repo

        # #389 S1a: 15-min auto-sync heartbeat. Only legacy (working-branch)
        # agents get it — source-mode agents track main read-only, and
        # auto-pushing to main would clobber protected branches. Operators
        # can toggle per-agent via PUT /api/agents/{name}/git/auto-sync.
        # Exception (#93): fork-to-own agents own their repo — auto-pushing
        # captures to their own main is the point.
        # ent#123: `and github_pat_for_agent` is a belt — tokenless is
        # provably source-mode+non-fork today, but auto-push must never
        # engage without credentials if that restriction is ever relaxed.
        # #2069: this exact condition is the single owner
        # `git_service._git_auto_sync_baked`, shared with the creation-time
        # `.gitignore` merge spawn so the merge covers EXACTLY the population
        # whose in-container auto-sync loop commits (ephemeral ghosts included).
        if git_service._git_auto_sync_baked(
            config, github_repo_for_agent, github_pat_for_agent, fork_upstream_repo
        ):
            env_vars['GIT_SYNC_AUTO'] = 'true'
        # trinity-enterprise#703: the pull cycle's fallback env — the DB flag
        # written below at creation is the one the loop reads live.
        if not config.ephemeral:
            env_vars['GIT_SYNC_PULL'] = 'true'

        # Source mode (default): Track source branch directly for pull-only sync
        # Legacy mode: Create a unique working branch for bidirectional sync
        if config.source_mode:
            env_vars['GIT_SOURCE_MODE'] = 'true'
            env_vars['GIT_SOURCE_BRANCH'] = config.source_branch or 'main'
            logger.info(
                f"GitHub template env vars set for {config.name}: "
                f"repo={github_repo_for_agent}, branch={config.source_branch or 'main'}, "
                f"source_mode=true, sync=true"
            )
        else:
            env_vars['GIT_WORKING_BRANCH'] = git_working_branch
            logger.info(
                f"GitHub template env vars set for {config.name}: "
                f"repo={github_repo_for_agent}, working_branch={git_working_branch}, "
                f"source_mode=false, sync=true"
            )


def _build_env_vars(
    config: AgentConfig,
    agent_mcp_key,
    trinity_mcp_url: str,
    tr: _TemplateResolution,
) -> tuple[dict, Optional[str]]:
    """Assemble the full container env in the monolith's exact sequence and
    return `(env_vars, auto_assigned_subscription_id)`."""
    env_vars = _build_base_env(config)
    # trinity-enterprise#1597: an agent created on the managed model source is
    # paid through it, so no subscription is auto-assigned. Inert (None) with no
    # provider, for non-Claude runtimes and for the system agent.
    managed = model_source_provider.agent_env(config.name, config.runtime)
    if managed is not None:
        model_source_provider.apply_env(env_vars, managed)
        auto_assigned_subscription_id = None
    else:
        auto_assigned_subscription_id = _apply_subscription_env(config, env_vars)
    _apply_gemini_and_otel_env(config, env_vars)
    _apply_mcp_and_auth_env(config, env_vars, agent_mcp_key, trinity_mcp_url)
    _apply_github_env(
        config,
        env_vars,
        tr.github_repo_for_agent,
        tr.github_pat_for_agent,
        tr.fork_upstream_repo,
        tr.git_working_branch,
        token_broker=tr.git_token_broker,
    )

    # #946 / #1081 Phase 2: opt an allowlisted pilot agent into the pull worker
    # pool. Returns {} (a no-op) for every non-pilot agent, so the default push
    # behavior is unchanged. See services/agent_service/pull_mode.py.
    from services.agent_service.pull_mode import apply_pull_mode_env
    apply_pull_mode_env(config.name, env_vars)
    return env_vars, auto_assigned_subscription_id


async def _create_env_with_model_source(
    config: AgentConfig,
    agent_mcp_key,
    trinity_mcp_url: str,
    tr: _TemplateResolution,
    *,
    prepared: Optional[bool] = None,
) -> tuple[dict, Optional[str], bool]:
    """trinity-enterprise#1597 (E5): ask the model source provider whether the
    new agent starts on the managed source BEFORE the env is built, so its first
    container starts there and no subscription is auto-assigned. Returns
    `(env_vars, auto_assigned_subscription_id, model_source_prepared)`; with no
    provider this is exactly `_build_env_vars` and `False`. `prepared` is the
    answer already asked by the orchestrator (`_ask_model_source`, ruling 3)."""
    if prepared is None:
        prepared = await _ask_model_source(config)
    try:
        env_vars, auto_assigned_subscription_id = _build_env_vars(
            config, agent_mcp_key, trinity_mcp_url, tr
        )
    except BaseException:
        if prepared:
            model_source_provider.abandon_create(config.name)
        raise
    return env_vars, auto_assigned_subscription_id, prepared


_MODEL_SOURCE_NEEDS_A_PERSON = {
    "code": "model_source_needs_a_person",
    "message": (
        "An agent cannot choose the model source or level for an agent it creates. "
        "A person chooses them on the agent's page."
    ),
}


def _refuse_agent_named_model_source(config: AgentConfig, current_user) -> None:
    """ent#1597 (F1, ruled): who pays for an agent is a person's choice. The
    choose/change routes take `require_person`, so an explicit `model_source`
    or `model_tier` on a create by any principal that is not a person (an
    agent-scoped key, a loopback vouched for an agent, a system, ops or
    connector key; ghost creates included) is refused here, before the provider
    is asked and so before anything is minted. Same predicate as
    `dependencies.assert_person`: a signed-in session or the person's own
    `user` key."""
    if current_user is None:
        return
    import dependencies
    if dependencies.is_person_principal(current_user) and not getattr(
        current_user, "vouched_source_agent", None
    ):
        return
    if (config.model_source or "").strip() or (config.model_tier or "").strip():
        raise HTTPException(status_code=403, detail=dict(_MODEL_SOURCE_NEEDS_A_PERSON))


async def _ask_model_source(config: AgentConfig, current_user=None) -> bool:
    """The provider's answer for a create (E5), as an HTTP refusal when it
    refuses. False with no provider.

    An agent principal that names neither field still reaches the provider:
    the instance default level is the admin's standing choice, and it applies
    to an agent-made agent as to any other create."""
    _refuse_agent_named_model_source(config, current_user)
    try:
        prepared = await model_source_provider.prepare_create(config.name, config.runtime, config)
    except model_source_provider.ModelSourceCreateRefused as e:
        raise HTTPException(status_code=e.status_code,
                            detail={"code": e.code, "message": e.message}) from None
    except model_source_provider.ModelSourceUnavailable:
        raise HTTPException(status_code=503, detail={
            "code": "model_source_unavailable",
            "message": "The model source could not be prepared for this agent. Try again later.",
        }) from None
    if not prepared and not getattr(config, "_runtime_from_template", False):
        # trinity-enterprise#1350: `_check_runtime` let this create through
        # because the source would pay. It does not, so the check it skipped
        # runs now: never an OpenCode agent with no provider.
        runtime_catalog.require_ready(config.runtime, config.runtime_model)
    return prepared


async def _workspace_volume_mount(config: AgentConfig, volumes: dict) -> None:
    """Get-or-create the durable per-agent workspace volume and mount it at
    /home/developer. A pre-existing volume is a DECLARED adopt (#1667 — the
    refusal gate already ran before the try-block)."""
    agent_volume_name = f"agent-{config.name}-workspace"
    # #1667: adopting a pre-existing volume is a DECISION, not a
    # fallthrough. This used to be get-then-create with no branch —
    # an existing volume was silently mounted as the new agent's
    # `/home/developer`, so whatever the previous holder of this
    # name left behind (its `.env`, its `.credentials.enc`, its
    # workspace) resurfaced inside a different agent, possibly a
    # different owner's. #1664's gate covers the case where a row
    # still claims the base (rename); this covers the case where
    # NOTHING claims it — a purge whose removal hit an in-use 409,
    # a crash between `volume_create` and the ownership INSERT
    # (creation writes the volume first — the reason the orphan
    # sweep carries a 1h creation grace), or a restored backup.
    #
    # Emptiness cannot be the discriminator: the one legitimate
    # adopter — deploy-local (#950) — PRE-POPULATES this volume with
    # the template before calling create, so a valid adopt is
    # non-empty. (And Docker auto-populates a named volume from the
    # image on first mount, so "empty" wouldn't even identify a
    # crashed create.) So the adopter declares itself, and everyone
    # else is refused.
    try:
        await volume_get(agent_volume_name)
        # Reaching here means the volume pre-exists. The refusal
        # gate above already ran, so this is a declared adopt —
        # deploy-local's pre-populated workspace (#950). Logged:
        # an adopt is never silent again (#1667).
        logger.info(
            "[#1667] adopting pre-existing workspace volume %s for %s",
            agent_volume_name,
            config.name,
        )
    except docker.errors.NotFound:
        await volume_create(
            name=agent_volume_name,
            labels=agent_volume_labels(config.name, 'agent-workspace'),
        )
    volumes[agent_volume_name] = {'bind': '/home/developer', 'mode': 'rw'}  # Persistent workspace


async def _shared_folder_mounts(
    config: AgentConfig, volumes: dict, template_shared_folders: Optional[dict],
    *, owner_username: Optional[str] = None,
) -> None:
    """Phase 9.11: apply the template-defined shared-folder config, then create/
    mount the expose volume and mount any consumable peer shared volumes.

    ``owner_username`` is the creator: the ownership row is written after the
    container is built, and the consume mounts' mode follows the owner's
    authority on each source (core-agent.md §9.3 FR-1)."""
    # First, write template-defined shared folder config to DB (if defined)
    if template_shared_folders:
        try:
            db.upsert_shared_folder_config(
                agent_name=config.name,
                expose_enabled=template_shared_folders.get("expose", False),
                consume_enabled=template_shared_folders.get("consume", False)
            )
            logger.info(f"Applied template shared folder config for {config.name}: expose={template_shared_folders.get('expose')}, consume={template_shared_folders.get('consume')}")
        except Exception as e:
            logger.warning(f"Failed to apply template shared folder config for {config.name}: {e}")

    shared_folder_config = db.get_shared_folder_config(config.name)
    if shared_folder_config:
        # If agent exposes a shared folder, create and mount the shared volume
        if shared_folder_config.expose_enabled:
            shared_volume_name = db.get_shared_volume_name(config.name)
            volume_created = False
            try:
                await volume_get(shared_volume_name)
            except docker.errors.NotFound:
                await volume_create(
                    name=shared_volume_name,
                    labels=agent_volume_labels(config.name, 'agent-shared'),
                )
                volume_created = True

            # Fix ownership of new volumes (Docker creates them as root)
            if volume_created:
                try:
                    await containers_run(
                        'alpine',
                        command='chown 1000:1000 /shared',
                        volumes={shared_volume_name: {'bind': '/shared', 'mode': 'rw'}},
                        remove=True
                    )
                except Exception as e:
                    logger.warning(f"Could not fix shared volume ownership: {e}")

            volumes[shared_volume_name] = {'bind': '/home/developer/shared-out', 'mode': 'rw'}

        # If agent consumes shared folders, mount available shared volumes
        if shared_folder_config.consume_enabled:
            try:
                consumed = consumed_shared_folders(config.name, owner_username)
            except OwnerBoundUnreadable as e:
                # trinity#5380: the owner bound could not be read. A new
                # container has nothing mounted yet, so building it without the
                # folders takes nothing away, and nothing is mounted that could
                # not be checked; the next start's drift check adds them once
                # the bound reads.
                logger.warning(
                    "[#5380] shared-folder owner bound for new agent %s could not be read (%s: %s); "
                    "creating it without consumed shared folders",
                    config.name, type(e.__cause__).__name__, e.__cause__,
                )
                consumed = []
            for source_agent, mode in consumed:
                source_volume = await folder_volumes.folder_volume(
                    source_agent, folder_volumes.SHARED, db_ops=db)
                mount_path = db.get_shared_mount_path(source_agent)
                # Only mount if the source volume exists
                try:
                    await volume_get(source_volume)
                    volumes[source_volume] = {'bind': mount_path, 'mode': mode}
                except docker.errors.NotFound:
                    # Source agent hasn't started yet or doesn't have shared volume
                    pass


async def _public_volume_mount(config: AgentConfig, volumes: dict) -> None:
    """FILES-001 Step 2: create + mount the per-agent public volume when file
    sharing is enabled (symmetric to the shared-folders expose flow)."""
    if db.get_file_sharing_enabled(config.name):
        public_volume_name = db.get_public_volume_name(config.name)
        public_volume_created = False
        try:
            await volume_get(public_volume_name)
        except docker.errors.NotFound:
            await volume_create(
                name=public_volume_name,
                labels=agent_volume_labels(config.name, 'agent-public'),
            )
            public_volume_created = True

        if public_volume_created:
            try:
                await containers_run(
                    'alpine',
                    command='chown 1000:1000 /public',
                    volumes={public_volume_name: {'bind': '/public', 'mode': 'rw'}},
                    remove=True,
                )
            except Exception as e:
                logger.warning(f"Could not fix public volume ownership: {e}")

        volumes[public_volume_name] = {'bind': db.get_public_mount_path(), 'mode': 'rw'}


async def _build_volume_mounts(
    config: AgentConfig,
    config_path: Path,
    credentials_path: Path,
    template_volume: Optional[dict],
    cred_files_volume: Optional[dict],
    template_shared_folders: Optional[dict],
    *,
    owner_username: Optional[str] = None,
) -> dict:
    """Assemble the container volume-mount spec: config/creds/encrypted-data
    binds, the durable workspace (skipped for volume-less ghosts, ent#69), the
    template/cred bind mounts, and the shared-folder + FILES-001 public volumes."""
    # Create per-agent persistent volume for /home/developer (Pillar III: Persistent Memory)
    # This ensures files created by the agent survive container restarts.
    # trinity-enterprise#69: ephemeral ghosts are VOLUME-LESS — their
    # /home/developer lives on the container writable layer (overlayfs),
    # auto-reclaimed by container removal. Volumes exist to survive
    # recreate, and ghosts never recreate.
    # #1811: the `encrypted-data:/data` mount was removed rather than copied
    # into the recovery path. It was dead AND unsafe:
    #   * nothing in the agent image ever touched /data — the Dockerfile only
    #     `mkdir`s it, and no code in docker/base-image references it;
    #   * the volume name was a LITERAL, so a single volume was mounted rw into
    #     every agent at once — a cross-agent read/write surface in a product
    #     whose premise is per-agent isolation. Unused today is not a guarantee.
    # Removing it here (instead of adding it to recreate_missing_container)
    # makes both paths agree and closes the surface. The volume itself is not
    # deleted, so anything historically written to it remains on the host.
    volumes = {
        str(config_path): {'bind': '/config/agent-config.yaml', 'mode': 'ro'},
        str(credentials_path): {'bind': '/config/credentials.json', 'mode': 'ro'},
    }
    if not config.ephemeral:
        await _workspace_volume_mount(config, volumes)

    if template_volume:
        volumes.update(template_volume)
    if cred_files_volume:
        volumes.update(cred_files_volume)

    await _shared_folder_mounts(config, volumes, template_shared_folders, owner_username=owner_username)
    await _public_volume_mount(config, volumes)
    return volumes


async def _create_agent_container(
    config: AgentConfig,
    volumes: dict,
    env_vars: dict,
    current_user: User,
    ephemeral_expires_at: Optional[str],
):
    """`docker run` the agent container with the baseline security posture
    (cap_drop ALL + mode caps, AppArmor, tmpfs #1098, mem/cpu limits). AC #5:
    the agent network is HARD-CODED here — agents never join the platform net."""
    # Get system-wide full_capabilities setting (not per-agent)
    full_capabilities = get_agent_full_capabilities()

    # Create container with security settings
    # Security principle: ALWAYS apply baseline security, even in full_capabilities mode
    # - Always drop ALL caps, then add back only what's needed
    # - Always apply AppArmor profile
    # - Always apply noexec,nosuid to /tmp
    container_labels = {
        'trinity.platform': 'agent',
        'trinity.agent-name': config.name,
        'trinity.ssh-port': str(config.port),
        'trinity.cpu': config.resources['cpu'],
        'trinity.memory': config.resources['memory'],
        'trinity.created': utc_now_iso(),
        'trinity.template': config.template or '',
        'trinity.agent-runtime': config.runtime or 'claude-code',
        'trinity.full-capabilities': str(full_capabilities).lower(),
        'trinity.base-image-version': get_platform_version(),
        # trinity-enterprise#1007: the effective create-time kind (#705), read
        # back on AgentStatus.kind and /info. Nothing else persists it.
        'trinity.kind': config.kind or 'agent',
    }
    if config.import_intent:
        # trinity-enterprise#15: ops-visible import provenance (a copy agent
        # is otherwise indistinguishable from a local agent post-hoc).
        container_labels['trinity.import-intent'] = config.import_intent
    if config.ephemeral:
        # trinity-enterprise#69: Docker-as-truth ghost markers — the GC
        # orphan pass reclaims labeled containers whose ownership row
        # is gone (backend restarted mid-create/mid-discard).
        container_labels['trinity.ephemeral'] = 'true'
        container_labels['trinity.ephemeral-expires-at'] = ephemeral_expires_at or ''
    if current_user.agent_name:
        # Part 2 spawn provenance rides on ANY agent-spawned creation
        # (durable or ephemeral), pairing with the DB columns.
        container_labels['trinity.spawned-by'] = current_user.agent_name

    try:
        return await containers_run(
            config.base_image,
            detach=True,
            name=f"agent-{config.name}",
            # trinity-enterprise#1168: published on AGENT_SSH_BIND_ADDRESS
            # (loopback by default), never a bare int (= every interface).
            ports=agent_ssh_port_binding(config.port),
            volumes=volumes,
            environment=env_vars,
            labels=container_labels,
            # Always apply AppArmor for additional sandboxing
            security_opt=['apparmor:docker-default'],
            # Always drop ALL capabilities first (defense in depth)
            cap_drop=['ALL'],
            # Add back only the capabilities needed for the mode
            cap_add=FULL_CAPABILITIES if full_capabilities else RESTRICTED_CAPABILITIES,
            read_only=False,
            # Always apply noexec,nosuid to /tmp for security (#1098: scratch
            # is redirected off this tiny tmpfs via the TMPDIR env var).
            tmpfs=AGENT_TMPFS_MOUNT,
            # #1871: bound the container's json-file log. Docker's default is
            # unbounded, so without this the log grows until the Docker data root
            # fills and dockerd wedges. Creation-time — see AGENT_LOG_CONFIG.
            log_config=AGENT_LOG_CONFIG,
            # #2541: born `unless-stopped` so the agent survives a host reboot or a
            # daemon restart. Docker's default is `no` — 8 of 19 agents stayed dead
            # ~42h after the 2026-09-04 power-off. Creation-time, like log_config.
            restart_policy=AGENT_RESTART_POLICY,
            network='trinity-agent-network',
            # #1197: cpu/memory normalized + validated above (raises 400 on
            # a bad template value), so these are guaranteed Docker-valid.
            mem_limit=config.resources['memory'],
            # #1126: nano_cpus (Linux CFS quota), NOT cpu_count — the latter
            # is Windows-only in docker-py and left NanoCpus=0, so newly
            # created agents never got a CPU limit on Linux.
            nano_cpus=int(config.resources['cpu']) * 1_000_000_000,
        )
    except Exception as exc:  # noqa: BLE001 — classified, then re-raised unchanged
        # trinity-enterprise#1168: Docker's "cannot assign requested address"
        # never names the knob that caused it. Only that one text is wrapped
        # (as a 400 naming AGENT_SSH_BIND_ADDRESS); everything else re-raises
        # as-is so the bind-conflict / name-conflict classifiers downstream
        # see the original exception.
        try:
            raise_for_ssh_bind_failure(exc)
        except AgentSshBindAddressError as named:
            raise HTTPException(status_code=400, detail=str(named)) from exc
        raise


async def _broadcast_agent_created(agent_status: AgentStatus, ws_manager) -> None:
    """Broadcast the `agent_created` WS event (best-effort, no-op without a
    ws_manager)."""
    if ws_manager:
        await ws_manager.broadcast(json.dumps({
            "event": "agent_created",
            # #3109: `type` too, like agent_started/agent_stopped — the
            # dashboard's dispatcher (stores/network.js) keys on `type`.
            "type": "agent_created",
            "data": {
                "name": agent_status.name,
                "status": agent_status.status,
                "port": agent_status.port,
                "created": agent_status.created.isoformat(),
                "resources": agent_status.resources,
                "container_id": agent_status.container_id
            }
        }))


_BUNDLED_AVATAR_NAMES = ("avatar.webp", "avatar.png")
_BUNDLED_AVATAR_MAX_BYTES = 2 * 1024 * 1024


def _install_bundled_avatar(config: AgentConfig) -> bool:
    """#2693: copy a `local:` template's bundled `avatar.webp`/`avatar.png` into
    the avatar store, so an agent has a face with no Gemini key and no network.

    Returns True only when a file was written. #4750: the caller then stamps it
    as a KEPT avatar (`is_default_avatar=0`) — a shipped image is the author's
    choice, so Generate Default Avatars leaves it alone; nothing written means
    the caller seeds a default as before. Always re-encoded through `optimize_avatar`: the deploy-local root holds
    user-uploaded templates, and a decode/re-encode is what keeps an arbitrary
    file from being served verbatim on the unauthenticated avatar route."""
    if not config.template or not config.template.startswith("local:"):
        return False
    # Both paths come from request fields. `_resolve_local_template_dir` and
    # agent-name validation already contain them, but CodeQL's
    # `py/path-injection` can't follow those callees — so the destination goes
    # through the avatar store's own barrier (`utils.avatar_paths`), and the
    # source is normalized and prefix-checked right here, as a plain string
    # with no Path rebuild after it.
    template_roots = tuple(os.path.join(str(r.resolve()), "") for r in _LOCAL_TEMPLATE_ROOTS)
    dest = avatar_paths.avatar_path_or_none(config.name, ".webp")
    if dest is None:
        return False
    template_dir = str(_resolve_local_template_dir(config.template[6:]))
    for filename in _BUNDLED_AVATAR_NAMES:
        source = os.path.normpath(os.path.join(template_dir, filename))
        if not source.startswith(template_roots):
            return False
        # The check above is on the name. What is read is where the name leads,
        # so that has to stay inside this template as well (ent#1363).
        real_source = os.path.realpath(source)
        if not real_source.startswith(os.path.join(os.path.realpath(template_dir), "")):
            logger.warning(
                "[AVATAR-003] bundled avatar %s of %s is a link out of its template; skipped",
                filename, config.template)
            continue
        source = real_source
        if not os.path.isfile(source) or os.path.getsize(source) > _BUNDLED_AVATAR_MAX_BYTES:
            continue
        from PIL import Image
        from utils.image_optimize import optimize_avatar

        with open(source, "rb") as f:
            data = f.read()
        # A 2 MB PNG can still declare a gigapixel canvas; read the header only.
        with Image.open(io.BytesIO(data)) as img:
            if img.width * img.height > 4096 * 4096:
                raise ValueError(f"bundled avatar is {img.width}x{img.height}, max 4096x4096")
        # Re-encode before opening `dest`: a failure must not leave a 0-byte file.
        out = optimize_avatar(data)
        avatar_paths.ensure_avatar_store()
        with open(dest, "wb") as f:
            f.write(out)
        logger.info(f"[AVATAR-003] Installed bundled avatar from {config.template} for {config.name}")
        return True
    return False


def _fetch_github_file_bytes(
    repo: str, pat: Optional[str], ref: Optional[str], filename: str, max_bytes: int
) -> Optional[bytes]:
    """ent#1173 (AC-2): Fetch raw bytes of a file from a GitHub repo via the
    contents API.  Returns None on 404 or any error. Only a 200 with valid
    base64 content returns bytes; everything else is None (best-effort caller).
    """
    import base64 as _base64
    import httpx as _httpx
    try:
        headers = {"Accept": "application/vnd.github+json"}
        if pat:
            headers["Authorization"] = f"Bearer {pat}"
        with _httpx.Client(timeout=10.0) as client:
            resp = client.get(
                f"https://api.github.com/repos/{repo}/contents/{filename}",
                headers=headers,
                params={"ref": ref} if ref else None,
            )
        if resp.status_code != 200:
            return None
        data = resp.json()
        raw = _base64.b64decode(data["content"])
        if len(raw) > max_bytes:
            logger.debug("[AVATAR-003] bundled avatar %s/%s is %d bytes (max %d); skipping",
                         repo, filename, len(raw), max_bytes)
            return None
        return raw
    except Exception as e:
        logger.debug("[AVATAR-003] could not fetch %s from %s: %s", filename, repo, e)
        return None


def _stamp_bundled_avatar(agent_name: str, prompt: Optional[str]) -> None:
    """#4570: point the agent at a just-installed GitHub bundled avatar.

    `db.get_avatar_identity` ignores a row whose identity prompt is empty, so a
    template that ships the file without an `avatar_prompt` still needs a
    prompt for `avatar_url` to resolve.
    #4750: stamped as KEPT (`set_avatar_identity`, is_default_avatar=0), not as
    a default — Generate Default Avatars leaves a shipped image alone, and the
    Workspace shows it (#4609). The owner replaces it with Generate or Delete.
    Log-and-continue: the agent is registered and works without an avatar.
    """
    identity_prompt = prompt or f"an AI agent named {agent_name}"
    try:
        db.set_avatar_identity(agent_name, identity_prompt, datetime.now(timezone.utc).isoformat())
        logger.info(f"[AVATAR-003] Stamped GitHub bundled avatar as kept (not a default) for {agent_name}")
    except Exception as e:
        logger.warning(f"[AVATAR-003] Failed to stamp GitHub bundled avatar for {agent_name}: {e}")


def _install_bundled_avatar_bytes(agent_name: str, data: bytes) -> bool:
    """ent#1173 (AC-2): install a GitHub template's bundled avatar from raw bytes.

    Unlike the `local:` path (which reads from a filesystem path), the GitHub
    path delivers raw bytes fetched from the API. Same size/pixel caps as the
    local version. Returns True only when a file was written, like the `local:`
    installer; the caller stamps it as kept (`_stamp_bundled_avatar`, #4750)
    only on True, so a refused destination leaves the row unstamped.
    """
    import io as _io
    from PIL import Image
    from utils.image_optimize import optimize_avatar

    dest = avatar_paths.avatar_path_or_none(agent_name, ".webp")
    if dest is None:
        return False
    with Image.open(_io.BytesIO(data)) as img:
        if img.width * img.height > 4096 * 4096:
            raise ValueError(f"bundled avatar is {img.width}x{img.height}, max 4096x4096")
    # Re-encode before opening `dest`: a failure must not leave a 0-byte file.
    out = optimize_avatar(data)
    avatar_paths.ensure_avatar_store()
    with open(dest, "wb") as f:
        f.write(out)
    logger.info(f"[AVATAR-003] Installed GitHub bundled avatar for {agent_name}")
    return True


def _template_run_limits(metadata) -> Optional[dict]:
    """A template's `run_limits:` (trinity-enterprise#1512), validated against
    the guardrails route's bounds. A bad one refuses the create with its
    named code: an agent built without the limits its template declares
    would run with the wrong ones and nobody would know."""
    from utils import run_limits
    if not isinstance(metadata, dict):
        return None
    try:
        return run_limits.parse(metadata.get("run_limits"), "The template's")
    except run_limits.RunLimitsError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _run_limits_admitted(current_user) -> bool:
    """trinity-enterprise#1512: may this caller write the new agent's run
    limits? The guardrails route's own gate (`require_person_or_capability(
    "agents.manage")` + owner). The creator owns what it creates, so the owner
    half holds by construction; an agent key needs the grant."""
    from dependencies import _is_capability_agent_key, capability_refusal, is_person_principal
    if _is_capability_agent_key(current_user):
        return capability_refusal(current_user, "agents.manage") is None
    return is_person_principal(current_user) and not getattr(
        current_user, "vouched_source_agent", None)


def _store_declared_run_limits(agent_name: str, limits: dict) -> None:
    """Store the declared run limits on the row `_register_agent` just made,
    with the record of what was declared (trinity-enterprise#1512).
    Best-effort like the other post-registration writes: the container
    already runs with them (baked into AGENT_GUARDRAILS), so a failed write
    is logged, never a failed create."""
    try:
        db.set_guardrails_config(
            agent_name,
            run_limits_policy.stored_with_declared(db.get_guardrails_config(agent_name), limits))
    except Exception as e:
        logger.warning("Could not store run limits for %s: %s", agent_name, e)


def _register_agent(
    config: AgentConfig,
    current_user: User,
    template_data: dict,
    ephemeral_expires_at: Optional[str],
    auto_assigned_subscription_id: Optional[str],
    declared_model: Optional[str] = None,
) -> None:
    """DB registration: ownership row (require_email #1129 + ephemeral fields +
    provenance), the ent#69 parent→child spawn edge, the auto-assigned
    subscription (#74), the AVATAR-003 avatar seed, the agent's own model
    (#4442), and default permissions.
    Each post-registration grant is log-and-continue (non-fatal)."""
    # #1129: seed require_email from the fleet-wide default
    # (secure-by-default ON) at creation; owners can override per agent.
    # trinity-enterprise#69 Part 2: spawn provenance is written for ANY
    # agent-spawned creation; the parent's key id (not just its name)
    # backs the control gate — a recycled name alone must never inherit
    # control of surviving children.
    spawned_by_key_id = None
    if current_user.agent_name:
        try:
            parent_key = db.get_agent_mcp_api_key(current_user.agent_name)
            spawned_by_key_id = parent_key.id if parent_key else None
        except Exception as e:
            logger.warning(f"Could not resolve parent key id for {current_user.agent_name}: {e}")
    db.register_agent_owner(
        config.name,
        current_user.username,
        require_email=get_agent_default_require_email(),
        is_ephemeral=bool(config.ephemeral),
        ephemeral_max_executions=(config.ephemeral.max_executions if config.ephemeral else None),
        ephemeral_expires_at=ephemeral_expires_at,
        spawned_by_agent=current_user.agent_name,
        spawned_by_key_id=spawned_by_key_id,
        # Ghosts default to 1 concurrent turn: bounds check-then-act
        # budget overshoot to a single in-flight execution and shrinks
        # the blast radius of an untrusted workspace.
        max_parallel_tasks=(1 if config.ephemeral else None),
    )

    # ent#1640: persist the optional display label set at creation. Reuses the
    # same setter as PUT /label (trim + blank→NULL), on the row just created.
    # Best-effort: a label write must never fail a successful agent creation —
    # the agent is fully functional under its slug without it.
    if config.display_label:
        try:
            db.set_display_label(config.name, config.display_label)
        except Exception as e:
            logger.warning(f"Could not set display label for {config.name}: {e}")

    # #4442: seed the agent's own model, the one its wakes and other
    # platform-started turns run on, from the request's runtime model or the
    # template's declared one. Fill-blank only, so another writer's value stays.
    # #4922: a new Claude Code agent that names neither starts on
    # `NEW_AGENT_DEFAULT_MODEL` (None where it must follow the platform default).
    try:
        _own_model = (config.runtime_model or declared_model
                      or agent_model_seed.new_agent_model(config.name, config.runtime))
        if _own_model:
            agent_model_seed.seed_default_model(config.name, _own_model, config.runtime, db_ops=db)
    except Exception as e:
        logger.warning(f"Could not seed the model of {config.name}: {type(e).__name__}")

    # #5118: the runtime its container was just given, so a rebuild after the
    # container is lost does not have to guess. The boot fill retries a miss.
    try:
        agent_runtime_record.record_created(
            config.name, config.runtime, config.runtime_model, db_ops=db)
    except Exception as e:
        logger.warning(f"Could not record the runtime of {config.name}: {type(e).__name__}")

    # trinity-enterprise#69 Part 2: auto-grant the parent→child
    # permission edge so the spawning agent can immediately
    # chat/list/info its child (the MCP layer gates on
    # agent_permissions; grant_default_permissions is deliberately
    # empty). created_by carries the spawn sentinel so a human grant
    # and an auto-grant stay distinguishable.
    if current_user.agent_name:
        try:
            db.add_agent_permission(
                current_user.agent_name,
                config.name,
                created_by=f"spawn:{current_user.agent_name}",
            )
            logger.info(
                f"Auto-granted spawn permission edge {current_user.agent_name} -> {config.name}"
            )
        except Exception as e:
            logger.warning(
                f"Failed to auto-grant spawn permission edge for {config.name}: {e}"
            )

    # Persist auto-assigned subscription (#74)
    if auto_assigned_subscription_id:
        try:
            db.assign_subscription_to_agent(config.name, auto_assigned_subscription_id)
        except Exception as e:
            logger.warning(f"Failed to persist subscription assignment for {config.name}: {e}")

    # AVATAR-003: Seed avatar prompt from template
    # (skipped for ephemeral ghosts — avatar generation is a paid,
    # durable-identity nicety a disposable agent never benefits from)
    _avatar_prompt = (template_data.get("avatar_prompt") if template_data else None) if not config.ephemeral else None
    if _avatar_prompt:
        _installed = False
        try:
            # #2693: install the template's bundled image BEFORE the DB row, so
            # `avatar_url` never points at a file that isn't there yet. A bad
            # image must not cost the prompt seed — that is the regeneration path.
            _installed = _install_bundled_avatar(config)
        except Exception as e:
            logger.warning(f"[AVATAR-003] Failed to install bundled avatar for {config.name}: {e}")
        try:
            _now = datetime.now(timezone.utc).isoformat()
            if _installed:
                # #4750: a shipped image is kept — Generate Default Avatars
                # leaves it alone and the Workspace shows it (#4609).
                db.set_avatar_identity(config.name, _avatar_prompt, _now)
                logger.info(f"[AVATAR-003] Stamped bundled avatar as kept (not a default) for {config.name}")
            else:
                db.set_default_avatar(config.name, _avatar_prompt, _now)
                logger.info(f"[AVATAR-003] Seeded avatar prompt from template for {config.name}")
        except Exception as e:
            logger.warning(f"[AVATAR-003] Failed to seed avatar prompt for {config.name}: {e}")

    # Phase 9.10: Grant default permissions (Option B - same-owner agents)
    try:
        permissions_count = db.grant_default_permissions(config.name, current_user.username)
        if permissions_count > 0:
            logger.info(f"Granted {permissions_count} default permissions for agent {config.name}")
    except Exception as e:
        logger.warning(f"Failed to grant default permissions for {config.name}: {e}")

    # Phase 7: git config was already reserved and persisted via
    # `reserve_and_generate_instance_id` earlier in this function
    # (S7 Layer 0). No second db.create_git_config call here — that
    # would either be a no-op (agent_name UNIQUE) or, worse, mask
    # a Layer 2 conflict.


def reconcile_declared_schedules(
    agent_name: str, declared: list, owner_username: str
) -> None:
    """Create a template's declared schedules on `agent_name`, skipping by name.

    Shaped as a RECONCILE primitive — it takes `agent_name`, not `AgentConfig`,
    so an operator-triggered "re-apply template" can call it unchanged. It is
    NOT hooked into container recreate today, deliberately: an eager
    re-materialize would resurrect schedules an operator deliberately deleted,
    which is strictly worse than the gap it would close. (ent#89 D2/D2b)

    Non-fatal by contract — the caller wraps the whole call, so a failure here
    (including the `list_agent_schedules` read) costs the schedules, never the
    agent.

    Counts come from ACTUAL outcomes, never from `len(declared)`:
    `db.create_schedule` returns **None** — it does not raise — on three silent
    paths (unknown user, no agent access, and the #1445 `is_agent_live`
    no-orphan gate), so a length-derived counter would report schedules that
    were never written.
    """
    if not declared:
        return

    # Name-match idempotency (AC #4). Known blind spot: `list_agent_schedules`
    # excludes soft-deleted rows (#834), so a soft-deleted schedule of the same
    # name does not suppress a re-create. Accepted and documented.
    seen = {s.name for s in db.list_agent_schedules(agent_name)}
    created = skipped = failed = 0

    for entry in declared:
        name = entry["name"]
        if name in seen:
            skipped += 1
            continue
        try:
            # `enabled` is passed EXPLICITLY: `ScheduleCreate.enabled` defaults
            # to True, so omitting it would arm every undeclared schedule and
            # invert AC #3.
            schedule = db.create_schedule(
                agent_name=agent_name,
                username=owner_username,
                schedule_data=ScheduleCreate(
                    name=name,
                    cron_expression=entry["cron"],
                    message=entry["message"],
                    enabled=entry["enabled"],
                    timezone=entry["timezone"],
                    description=entry["description"],
                ),
            )
        except Exception as e:  # noqa: BLE001 — one bad entry never costs the rest
            failed += 1
            logger.warning(
                "[ent#89] Failed to create declared schedule %r for %s: %s",
                name, agent_name, e,
            )
            continue
        if not schedule:
            failed += 1
            logger.warning(
                "[ent#89] Declared schedule %r for %s was not created "
                "(no user, no access, or the agent is not live)",
                name, agent_name,
            )
            continue
        seen.add(name)
        created += 1

    logger.info(
        "[ent#89] Declared schedules for %s: %d created, %d already existed, "
        "%d failed (%d declared)",
        agent_name, created, skipped, failed, len(declared),
    )


# §21.3.4 — template-declared library skills ----------------------------------

# Creation starts the container directly (not via `start_agent_internal`), so
# nothing else delivers assigned skills until the agent's next start. Startup can
# install plugins and clone repos, so the readiness wait is generous. A constant,
# not a setting: a missed delivery is repaired by the next start anyway.
LIBRARY_SKILLS_READY_TIMEOUT_S = 900

# Strong refs for the fire-and-forget deliveries (the asyncio `create_task`
# garbage-collection footgun; same pattern as `spawn_gitignore_merge_after_clone`).
_inflight_library_skill_deliveries: set = set()


async def _permitted_library_skills(
    request: Optional[Request], current_user, declared: list, agent_name: str,
) -> list:
    """The declared names this creator may have assigned — all or none.

    The §21.3.1 fence, applied at creation: assigning skills is the
    `skills.manage` capability. People, user keys and the system key pass; an
    agent key passes only while its agent holds the grant; every other scope,
    and a principal with no scope at all, is refused. Without this, any agent
    key could obtain library skills by creating an agent from a template that
    names them. A refusal costs the skills, never the creation.

    Audited like the route fence: a refusal leaves a `capability_refused` row
    and an agent key the grant admits leaves a `capability_used` row. Both
    writers are best-effort and safe with `request=None`.
    """
    if not declared:
        return []
    try:
        from db.capability_grants import CAPABILITY_SKILLS_MANAGE
        from dependencies import (
            _audit_capability, capability_refusal, record_capability_use,
        )

        refusal = capability_refusal(current_user, CAPABILITY_SKILLS_MANAGE)
        if refusal is None:
            await record_capability_use(
                request, current_user, CAPABILITY_SKILLS_MANAGE, target=agent_name,
            )
            return list(declared)
        logger.warning(
            "[§21.3.4] Not assigning template library_skills %s: the creating key "
            "lacks skills.manage (%s). The agent is created without them.",
            declared, refusal[0],
        )
        await _audit_capability(
            request, current_user, "capability_refused", CAPABILITY_SKILLS_MANAGE,
            agent_name, code=refusal[0], library_skills=list(declared),
        )
    except Exception as e:  # noqa: BLE001 — runs inside the creation fence
        logger.warning(
            "[§21.3.4] Could not check skills.manage for template library_skills "
            "(%s); the agent is created without them.", e,
        )
    return []


def _library_skills_attribution(current_user) -> Optional[str]:
    """`dependencies.acting_agent_name`, never raising (it runs inside the
    creation fence). None for a person, the agent for an agent or system key."""
    try:
        from dependencies import acting_agent_name

        return acting_agent_name(current_user)
    except Exception:  # noqa: BLE001
        return None


async def _assign_declared_library_skills(
    agent_name: str, declared: list, owner_username: str,
    assigned_by_agent: Optional[str],
    *,
    current_user=None,
    request: Optional[Request] = None,
) -> list:
    """Assign each declared name the library has, as the owner. Returns the
    names now assigned. Names the library lacks are skipped and logged; the
    route's own rule (assign only what the library has) applies here too.

    The gates follow the rows before anything is delivered (ent#753), as on
    every other `agent_skills` writer; the reconcile never raises. It runs as
    `current_user`, the creating principal, so a default gate applied here is
    set by and audited to whoever created the agent, with the request's ip,
    endpoint and id when there is a request (a system deploy has none). A
    caller that supplies no principal gets the actor-less `system` context."""
    from services import skill_gate_map_service
    from services.skill_service import skill_service

    assigned: list = []
    missing: list = []
    for name in declared:
        if not skill_service.get_skill(name):
            missing.append(name)
            continue
        db.assign_skill(
            agent_name, name, owner_username, assigned_by_agent=assigned_by_agent,
        )
        assigned.append(name)
    if missing:
        logger.warning(
            "[§21.3.4] Template library_skills not in the skills library, skipped "
            "for %s: %s", agent_name, missing,
        )
    if assigned:
        if current_user is None:
            gate_ctx = skill_gate_map_service.GateContext(trigger="assignment")
        else:
            # Built as `skill_assignment_service.sync_gates` builds it.
            gate_ctx = skill_gate_map_service.gate_context(
                current_user, trigger="assignment",
                ip=request.client.host if request is not None and request.client else None,
                endpoint=request.scope.get("path") if request is not None else None,
                request_id=(
                    getattr(request.state, "request_id", None)
                    if request is not None else None
                ),
            )
        await skill_gate_map_service.reconcile_library_gates(agent_name, ctx=gate_ctx)
        logger.info("[§21.3.4] Assigned library skills to %s: %s", agent_name, assigned)
    return assigned


async def _deliver_library_skills_when_ready(agent_name: str) -> None:
    """Wait for the new agent's server, then run the start-path injection.

    Reuses `lifecycle.inject_assigned_skills`, so sets, gates and the prune
    behave exactly as on a start. Never raises: assignments are already in the
    DB, so the next agent start delivers anything this misses.
    """
    from . import lifecycle

    try:
        ready = await lifecycle.wait_for_agent_ready(
            agent_name, timeout_s=LIBRARY_SKILLS_READY_TIMEOUT_S
        )
        if not ready:
            logger.warning(
                "[§21.3.4] %s was not ready within %ss; its library skills will "
                "be delivered on its next start.",
                agent_name, LIBRARY_SKILLS_READY_TIMEOUT_S,
            )
            return
        result = await lifecycle.inject_assigned_skills(agent_name)
        logger.info(
            "[§21.3.4] Delivered library skills to %s: %s",
            agent_name, (result or {}).get("status"),
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "[§21.3.4] Could not deliver library skills to %s (%s); they will be "
            "delivered on its next start.", agent_name, e,
        )


def _spawn_library_skill_delivery(agent_name: str) -> None:
    """Fire `_deliver_library_skills_when_ready` without delaying creation.
    With no running loop the coroutine is closed and logged, never raised."""
    coro = _deliver_library_skills_when_ready(agent_name)
    try:
        task = asyncio.create_task(coro)
    except RuntimeError as e:
        coro.close()
        logger.info(
            "[§21.3.4] Library skill delivery for %s deferred to its next start "
            "(no event loop: %s).", agent_name, e,
        )
        return
    _inflight_library_skill_deliveries.add(task)
    task.add_done_callback(_inflight_library_skill_deliveries.discard)


async def _materialize_agent_files(
    config: AgentConfig,
    template_data: dict,
    github_repo_for_agent: Optional[str],
    fork_upstream_repo: Optional[str],
    github_pat_for_agent: Optional[str] = None,
    declared_schedules: Optional[list] = None,
    owner_username: str = "",
    declared_plugins: Optional[dict] = None,
    declared_metrics: Optional[list] = None,
    *,
    declared_library_skills: Optional[list] = None,
    library_skills_assigned_by_agent: Optional[str] = None,
    current_user=None,
    request: Optional[Request] = None,
    defer_library_skill_delivery: bool = False,
) -> bool:
    """Materialize the S4 persistent-state allowlist (#383), the declared
    data_paths (#1169), the declared `plugins:` (#1704) and the declared
    `schedules:` (trinity-enterprise#89) into the agent, reconcile the declared
    `metrics:` into the registry (ent#477), then opt non-source-mode GitHub
    agents into the auto-sync heartbeat (#389). All are non-fatal.

    #4890: with `defer_library_skill_delivery`, assigned library skills are
    not delivered from here; the return value is True when a delivery is owed,
    and the caller starts it (`_spawn_library_skill_delivery`) once the
    instructions given at creation are in CLAUDE.md."""
    library_skill_delivery_owed = False
    # S4 (#383): Materialize persistent-state allowlist into the agent.
    # Runtime sync/reset paths read `.trinity/persistent-state.yaml`;
    # template.yaml is only read at creation (10-min cache), so this
    # is the source of truth going forward. Non-fatal on failure —
    # reset operations fall back to the default list at read time.
    persistent_state = (
        (template_data or {}).get(
            "persistent_state", git_service.DEFAULT_PERSISTENT_STATE
        )
    )
    try:
        await git_service.materialize_persistent_state(
            config.name, persistent_state
        )
    except Exception as e:
        logger.warning(
            f"[S4] Failed to materialize persistent-state.yaml for "
            f"{config.name}: {e}"
        )

    # #1169: Materialize the declared `data_paths` into the agent.
    # Opt-in (empty list = no-op), so undeclared agents are
    # untouched. Writes `.trinity/data-paths.yaml` and gitignores the
    # `data/` root in the agent's own .gitignore. Non-fatal — the
    # home volume is already durable; the declaration just enables
    # selective snapshot/export and keeps runtime data out of git.
    data_paths = (template_data or {}).get(
        "data_paths", git_service.DEFAULT_DATA_PATHS
    )
    try:
        await git_service.materialize_data_paths(
            config.name, data_paths
        )
    except Exception as e:
        logger.warning(
            f"[#1169] Failed to materialize data-paths.yaml for "
            f"{config.name}: {e}"
        )

    # #1704: materialize the template's declared Claude Code `plugins:` into a
    # COMMITTED `.trinity/plugins.yaml`, so the plugin selection survives a
    # git-based reconstitution (the boot hook re-installs anything missing).
    # Opt-in (empty = no-op) and ghost-skipped: an ephemeral agent never
    # recreates and never persists. Non-fatal — sits inside the destructive
    # rollback fence, so a raise here must never cost a successful creation
    # (`declared_plugins` comes from the resolver, NOT `template_data`, since the
    # `github:` path never populates the latter).
    if declared_plugins and not config.ephemeral:
        try:
            await git_service.materialize_plugins(
                config.name, declared_plugins
            )
        except Exception as e:
            logger.warning(
                f"[#1704] Failed to materialize plugins.yaml for "
                f"{config.name}: {e}"
            )

    # §21.3.4: assign the template's declared `library_skills:` as the owner,
    # reconcile the agent's skill gates as the creating principal
    # (`current_user`, with `request` for the audit row; both optional), then
    # deliver them once the agent is ready. `declared_library_skills` has
    # already passed the §21.3.1 fence (`_permitted_library_skills`). Ghost-
    # skipped (an ephemeral agent never persists an assignment), and non-fatal
    # inside the rollback fence: a raise must never cost a successful creation.
    if declared_library_skills and not config.ephemeral:
        try:
            assigned = await _assign_declared_library_skills(
                config.name, declared_library_skills, owner_username,
                library_skills_assigned_by_agent,
                current_user=current_user, request=request,
            )
            if assigned:
                if defer_library_skill_delivery:
                    library_skill_delivery_owed = True
                else:
                    _spawn_library_skill_delivery(config.name)
        except Exception as e:  # noqa: BLE001
            logger.warning(
                f"[§21.3.4] Failed to assign template library skills to "
                f"{config.name}: {e}"
            )

    # trinity-enterprise#89: materialize the template's declared `schedules:`.
    # The ghost skip lives HERE rather than in the helper: schedules on an
    # ephemeral agent are a 400 by ent#69 fleet hygiene, and a new caller must
    # exclude ghosts itself. The try/except wraps the ENTIRE call, including
    # the helper's `list_agent_schedules` read — this whole function sits inside
    # the destructive rollback fence, so a raise that escapes here would roll
    # back a successful creation over a schedule.
    if declared_schedules and not config.ephemeral:
        try:
            reconcile_declared_schedules(
                config.name, declared_schedules, owner_username
            )
        except Exception as e:
            logger.warning(
                f"[ent#89] Failed to materialize declared schedules for "
                f"{config.name}: {e}"
            )

    # ent#477: reconcile the template's declared `metrics:` into the registry.
    # Unconditional on the declaration (unlike plugins/schedules above, which
    # are gated on a non-empty one): an empty declaration is a legitimate
    # reconcile — it is how a template that dropped its block retires the rows
    # it used to declare — and at CREATE the agent has no rows, so the empty
    # case costs one SELECT and writes nothing. Ghost-skipped for the ent#69
    # reason: an ephemeral agent is deleted whole, and its rows would exist
    # only to cascade. Non-fatal and inside the destructive rollback fence, so
    # a raise here must never cost a successful creation.
    if not config.ephemeral:
        try:
            metric_registry.reconcile_declared_metrics(
                config.name, declared_metrics or [], source="create",
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(
                f"[ent#477] Failed to reconcile declared metrics for "
                f"{config.name}: {e}"
            )

    # #389 S1a: opt non-source-mode GitHub-template agents into the
    # auto-sync heartbeat by default. Source-mode agents stay opt-in
    # (auto-pushing to main would clobber protected branches) —
    # except fork-to-own agents (#93), which own their repo.
    # ent#123: tokenless agents never auto-push (belt — see _apply_github_env).
    # #3010: the DB flag is now the ONLY gate the agent's loop obeys, so it is
    # written from the SAME predicate that bakes GIT_SYNC_AUTO — ghosts
    # included, since the baked env has always auto-pushed them (the old
    # `and not config.ephemeral` here only made env and DB disagree at birth).
    if git_service._git_auto_sync_baked(
        config, github_repo_for_agent, github_pat_for_agent, fork_upstream_repo
    ):
        try:
            db.set_git_auto_sync_enabled(config.name, True)
        except Exception as e:
            # Loud: with the DB authoritative, a lost write leaves this agent's
            # auto-sync OFF until an owner toggles it on.
            logger.error(
                f"Failed to enable auto-sync for {config.name}: {e}"
            )
        # trinity-enterprise#705: an agent whose repository IS the agent pauses
        # its schedules while its work cannot reach the repo, rather than piling
        # up work that exists only on a container disk. A deployment never
        # reaches here with auto-push, but is excluded by name as well.
        if (config.kind or "agent") == "agent":
            try:
                db.set_freeze_schedules_if_sync_failing(config.name, True)
            except Exception as e:
                logger.error(
                    f"Failed to enable freeze-on-sync-failure for {config.name}: {e}"
                )

    # trinity-enterprise#703: the container pulls origin on its own — for every
    # `github:` agent, source mode included (a pull-only agent is exactly the one
    # that needs a pull). Ghosts are excluded: their workspace is throwaway.
    if github_repo_for_agent and not config.ephemeral:
        try:
            db.set_git_pull_sync_enabled(config.name, True)
        except Exception as e:
            logger.error(f"Failed to enable the pull cycle for {config.name}: {e}")

    # #2069: the fleet-wide `.gitignore` merge never ran at creation, so the
    # 15-min in-container auto-sync loop (on from birth for the GIT_SYNC_AUTO
    # set — non-source/fork `github:` agents, ephemeral ghosts INCLUDED) staged
    # `.trinity/` runtime state + the root-level `.env`/`.mcp.json` into a
    # user-owned repo before any Push could migrate the list. Land the canonical
    # list after startup.sh's FULL git setup (gated inside the merge on
    # agent-server /health readiness, which follows the clone+checkout at
    # startup.sh:517) and before the first auto-sync cycle. Fire-and-forget so it
    # adds no creation latency; non-fatal. Gated on the SAME predicate that
    # bakes GIT_SYNC_AUTO and writes the DB flag above (#3010), so the merge
    # covers exactly the auto-committing population.
    if git_service._git_auto_sync_baked(
        config, github_repo_for_agent, github_pat_for_agent, fork_upstream_repo
    ):
        git_service.spawn_gitignore_merge_after_clone(config.name)
    return library_skill_delivery_owed


def _rollback_failed_creation(handles: _RollbackHandles) -> None:
    """The except-path DB/quota rollback: the agent_git_config reservation, the
    ephemeral quota slot, and the agent MCP key — each guarded, each
    best-effort.

    Scope note (ent#313): this function stays DB/quota-only, but its old
    docstring justified the omission by saying the container and volumes were
    "left for the cleanup watchdog". No such watchdog exists for a
    non-ephemeral agent, so that deferral leaked a running, ownerless
    container. The container is now reclaimed by
    ``_reclaim_failed_creation_container``, called right after this one.
    """
    # trinity-enterprise#1597 (E5): a create prepared on the managed model
    # source is abandoned (the provider queues its key's revoke; DB only).
    if handles.model_source_prepared:
        model_source_provider.abandon_create(handles.agent_name)
    # S7 Layer 0 (#382): if anything after the reservation fails,
    # roll back the agent_git_config row so the working branch is
    # released and a retry can claim it fresh.
    if handles.github_repo_for_agent and handles.git_instance_id:
        try:
            db.delete_git_config(handles.agent_name)
        except Exception as cleanup_exc:
            logger.warning(
                "Failed to roll back agent_git_config for %s after "
                "creation failure: %s",
                handles.agent_name,
                cleanup_exc,
            )
    # trinity-enterprise#69: release the reserved ephemeral quota slot
    # so a failed creation doesn't permanently consume owner capacity.
    if handles.ephemeral_slot_reserved and handles.ephemeral_owner_id is not None:
        try:
            ephemeral_service.release_ephemeral_slot(handles.ephemeral_owner_id)
        except Exception as cleanup_exc:
            logger.warning(
                "Failed to release ephemeral quota slot for %s after "
                "creation failure: %s",
                handles.agent_name,
                cleanup_exc,
            )
    # #1197: the agent-scoped MCP key is minted before container
    # creation, so a failure here would otherwise leave an orphaned
    # mcp_api_keys row (one per failed attempt). Roll it back too.
    if handles.agent_mcp_key:
        try:
            db.delete_agent_mcp_api_key(handles.agent_name)
        except Exception as cleanup_exc:
            logger.warning(
                "Failed to roll back MCP key for %s after creation "
                "failure: %s",
                handles.agent_name,
                cleanup_exc,
            )


def _cleanup_copy_artifacts(handles: _RollbackHandles) -> None:
    """trinity-enterprise#15: copy-intent except-path cleanup — the staged
    snapshot dir (best-effort, idempotent) and the volume THIS attempt
    pre-populated. Called AFTER ``_reclaim_failed_creation_container`` so a
    created-then-reclaimed container no longer holds the volume mount.
    Removing the volume keeps the #1667 leftover-volume guard from 409ing the
    user's retry; safe because ``copy_volume_name`` is set only after this
    attempt created+populated it."""
    snapshot_import.cleanup_staging(handles.copy_staging_dir)
    client = docker_service.get_docker_client()
    if handles.copy_volume_name and client:
        try:
            client.volumes.get(handles.copy_volume_name).remove(force=True)
        except Exception as cleanup_exc:  # noqa: BLE001 — NotFound/in-use both fine
            logger.warning(
                "Failed to remove pre-populated copy volume %s after creation "
                "failure (the #1581 orphan sweep will reclaim it): %s",
                handles.copy_volume_name,
                cleanup_exc,
            )


def _is_container_name_conflict(exc: BaseException) -> bool:
    """True when the failure is Docker refusing a duplicate container name.

    On a 409 the daemon created NOTHING, so any `agent-{name}` container that
    exists belongs to somebody else — a live agent of this install, or (on a
    shared Docker daemon: git worktrees, a second stack) another install's
    agent entirely. Removing it would be catastrophic, so this is the first
    thing the reclaim checks.
    """
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        # Duck-typed on purpose: `isinstance(exc, docker.errors.APIError)` raises
        # `TypeError: isinstance() arg 2 must be a type` wherever the docker
        # module is a test double, which would propagate out of a function whose
        # whole contract is "never raises" and REPLACE the creation error the
        # caller is trying to report. Any exception carrying a 409 response is
        # the signal we want, whatever its class.
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status == 409:
            return True
        text = str(exc).lower()
        if "already in use" in text or "conflict" in text:
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def _created_by_this_attempt(container, floor_ts: Optional[str]) -> bool:
    """True only if the container's own `trinity.created` label is at or after
    the instant this creation attempt entered the docker block.

    Fail-closed: a missing floor, a missing label, or an unparseable value all
    return False. The cost of a false negative is one orphan an operator removes
    by hand; the cost of a false positive is deleting a running agent.
    """
    if not floor_ts:
        return False
    try:
        labels = (container.attrs or {}).get("Config", {}).get("Labels") or {}
        created = labels.get("trinity.created")
        if not created:
            return False
        return parse_iso_timestamp(created) >= parse_iso_timestamp(floor_ts)
    except Exception as exc:  # noqa: BLE001 — unparseable ⇒ not ours
        logger.warning(
            "ent#313: could not establish creation provenance for a container: %s",
            exc,
        )
        return False


# #2215 D2: bounded port-bind-conflict retry around `_create_agent_container`.
# The per-port Redis reservation (docker_service, D1) is fail-open, so a Redis
# outage/restart, an expired reservation, or a foreign host process can still
# surface as a bind failure at `containers.run` — this belt converges those
# within the same create call, before the caller (e.g. a first-run seed deploy)
# computes a permanently-latched `partial`.
_PORT_BIND_RETRY_MAX_ATTEMPTS = 3


def _is_port_bind_conflict(exc: BaseException) -> bool:
    """True when the failure is Docker failing to BIND the published SSH port.

    Deliberately NARROW — exactly two daemon phrasings:
      * "port is already allocated"  (docker-proxy, native Linux)
      * "address already in use"     (userland-proxy phrasing, Docker Desktop)
    and deliberately NOT the generic "conflict": daemon-unreachable / timeout /
    name-conflict errors must bubble immediately without burning retries.

    NOTE the overlap with `_is_container_name_conflict`, whose text fallback
    matches the bare substring "already in use" — which Docker Desktop's bind
    failure CONTAINS. A bind conflict proves `containers.create` SUCCEEDED
    (only the start/bind failed) — the exact opposite of a name conflict (the
    daemon created NOTHING) — so wherever both could match, bind must be
    classified FIRST (see `_reclaim_failed_creation_container`). Duck-typed,
    cycle-guarded cause/context walk, mirroring `_is_container_name_conflict`
    (never `isinstance` against the docker module — it may be a test double).
    """
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        # Defensive str(): docker.errors.APIError.__str__ dereferences response
        # attributes and can itself raise on a partial/stubbed response object —
        # and this classifier runs inside the never-raises reclaim (D2b), where
        # a raise would REPLACE the creation error being reported.
        try:
            text = str(exc).lower()
        except Exception:
            text = ""
        if "port is already allocated" in text or "address already in use" in text:
            return True
        exc = exc.__cause__ or exc.__context__
    return False


async def _cleanup_bind_failed_container(agent_name: str, floor_ts: Optional[str]) -> bool:
    """Remove the Created container a failed port bind left behind (#2215 D2).

    A bind failure means `containers.create` succeeded and only the start
    failed — the daemon holds a Created `agent-{name}` husk that would 409 the
    next attempt's name. Runs on EVERY bind-classified attempt, the final one
    included, so a bind husk is never handed to the generic ent#313 reclaim
    still on the name.

    Returns True only when the name is PROVABLY clear for another attempt
    (husk removed, or no container exists). Returns False on ANY doubt —
    ownership row present, lookup failure, unprovable provenance, removal
    failure — so the caller aborts retries and re-raises the ORIGINAL bind
    error (the outer ent#313 reclaim then takes its own gated removal shot via
    the bind-before-name precedence guard there). Proceeding after a failed
    removal would make the next attempt 409 against our OWN husk, which the
    reclaim reads as "not ours" and strands.

    The lookup is a direct `containers.get`, NOT `get_agent_container`: that
    helper flattens a lookup FAILURE into "absent", and here absent means
    "safe to retry" while failure must abort. NotFound is duck-typed off the
    response status (the `_is_container_name_conflict` rationale — the docker
    module may be a test double).
    """
    try:
        if db.is_agent_name_reserved(agent_name):
            # Ownership-gate parity with the ent#313 reclaim: on a shared
            # daemon the name may be claimed by an agent that is not ours.
            logger.warning(
                "#2215: %s has an ownership row — leaving its container alone; "
                "aborting port retries",
                agent_name,
            )
            return False
    except Exception as lookup_exc:  # noqa: BLE001 — fail closed
        logger.warning(
            "#2215: ownership lookup failed for %s (%s) — aborting port retries",
            agent_name,
            lookup_exc,
        )
        return False
    try:
        target = docker_service.get_docker_client().containers.get(f"agent-{agent_name}")
    except Exception as lookup_exc:  # noqa: BLE001
        status = getattr(getattr(lookup_exc, "response", None), "status_code", None)
        if status == 404:
            # No husk — the daemon kept nothing; the name is clear.
            return True
        logger.warning(
            "#2215: container lookup failed for %s (%s) — aborting port retries",
            agent_name,
            lookup_exc,
        )
        return False
    if not _created_by_this_attempt(target, floor_ts):
        logger.warning(
            "#2215: a container named agent-%s exists but is not provably this "
            "attempt's — aborting port retries",
            agent_name,
        )
        return False
    try:
        await container_remove(target, force=True)
    except Exception as remove_exc:  # noqa: BLE001
        logger.warning(
            "#2215: could not remove the bind-failed container for %s (%s) — "
            "aborting port retries",
            agent_name,
            remove_exc,
        )
        return False
    logger.info(
        "#2215: removed the bind-failed container for %s before the port retry",
        agent_name,
    )
    return True


async def _run_agent_container_with_port_retry(
    config: AgentConfig,
    volumes: dict,
    env_vars: dict,
    current_user: User,
    ephemeral_expires_at: Optional[str],
    handles: "_RollbackHandles",
    auto_allocated_port: bool,
):
    """`_create_agent_container` with a bounded port-bind-conflict retry (#2215).

    The D1 reservation is fail-open, so a collision can still surface at
    `containers.run` (Redis down/restarted, reservation expired, a foreign
    process on the host). On a bind-classified failure, in strict order:
    (1) record the failed port; (2) clean up the leaked husk — on EVERY
    bind-classified attempt, the final one included; (3) if attempts remain,
    re-allocate with the failed ports excluded and retry. Bounded at
    `_PORT_BIND_RETRY_MAX_ATTEMPTS` total attempts, and gated on the port
    having been AUTO-allocated — a caller-pinned port never silently moves.
    Any cleanup doubt aborts and re-raises the ORIGINAL bind error, never the
    cleanup error. Mutating `config.port` between attempts is safe: it is
    consumed only inside `_create_agent_container` (label + ports map, rebuilt
    per call) and no DB copy of the port exists anywhere.
    """
    attempted_ports: set = set()
    attempt = 1
    while True:
        try:
            return await _create_agent_container(
                config, volumes, env_vars, current_user, ephemeral_expires_at
            )
        except Exception as exc:  # noqa: BLE001 — non-bind re-raised immediately
            if not auto_allocated_port or not _is_port_bind_conflict(exc):
                raise
            attempted_ports.add(config.port)
            if not await _cleanup_bind_failed_container(
                config.name, handles.container_floor_ts
            ):
                # Cleanup doubt: abort — the bare raise re-raises the ORIGINAL
                # bind error, so the outer ent#313 reclaim gets its own shot.
                raise
            if attempt >= _PORT_BIND_RETRY_MAX_ATTEMPTS:
                raise
            new_port = get_next_available_port(exclude=attempted_ports)
            logger.warning(
                "#2215: port %s was already bound — retrying %s on port %s "
                "(attempt %d/%d)",
                config.port,
                config.name,
                new_port,
                attempt + 1,
                _PORT_BIND_RETRY_MAX_ATTEMPTS,
            )
            config.port = new_port
            attempt += 1


async def _reclaim_failed_creation_container(
    handles: _RollbackHandles, container, exc: BaseException
) -> None:
    """ent#313 — remove the container a failed creation left behind, and clear
    the per-agent Redis keyspace.

    Before this, `_rollback_failed_creation` rolled back only DB/quota handles
    and deferred the container to "the cleanup watchdog" — which does not exist
    for a non-ephemeral agent (`_sweep_ephemeral_agents` is gated on the
    `trinity.ephemeral` label). The two guards deadlocked: nothing removed the
    container, and because the container kept its workspace volume mounted, the
    #1581 orphan-volume sweep could never advance its unattached-strike counter
    either. The agent still appeared in the fleet listing, which is
    Docker-as-truth (Invariant #11) — a phantom with no `agent_ownership` row.

    Two arrival shapes, because the reported failure has no handle:

    * `container` is not None — the create returned and a later step raised.
      Ownership is unambiguous; remove by handle.
    Both shapes first require that the name has NO `agent_ownership` row: the
    create registers the row before the last step, so a late failure must not
    strip the container off an agent the DB already considers created.

    * `container` is None — the failure happened INSIDE `containers.run`
      (the observed case: a 60s Docker read timeout). The daemon may still have
      created it, so re-derive by name — under three fail-closed gates, since a
      lookup by name can resolve to a container this attempt did not create:
      not a name conflict (above), no `agent_ownership` row (a concurrent
      creation that won the name has already registered one), and the
      `trinity.created` provenance check.

    Never raises: this runs inside the creation except-path, which must keep
    reporting the original failure.
    """
    agent_name = handles.agent_name
    target = container

    # Gate BOTH arrival shapes on ownership. Registration happens inside the
    # same try, so a failure in a LATER step (file materialization) arrives here
    # with the row already written — and this is the one case where removing the
    # container makes things worse: the agent would become a row with no
    # container, still holding its name, where before it was at least present
    # and deletable through the normal path. It also covers the no-handle race
    # where a concurrent creation won the name and registered it.
    try:
        if db.is_agent_name_reserved(agent_name):
            logger.warning(
                "ent#313: %s already has an ownership row — leaving its "
                "container in place (delete the agent to remove both)",
                agent_name,
            )
            return
    except Exception as lookup_exc:  # noqa: BLE001 — fail closed
        logger.warning(
            "ent#313: ownership lookup failed for %s; leaving any container in "
            "place: %s",
            agent_name,
            lookup_exc,
        )
        return

    if target is None:
        # #2215 D2b: classify bind-conflict BEFORE the name-conflict decline —
        # Docker Desktop's bind failure ("… bind: address already in use")
        # contains the name-conflict text fallback's substring, but a bind
        # conflict proves the create SUCCEEDED, so fall through to the
        # fail-closed lookup + ownership + provenance gates instead.
        if _is_container_name_conflict(exc) and not _is_port_bind_conflict(exc):
            logger.info(
                "ent#313: creation of %s hit a container-name conflict — the "
                "existing container is not ours, leaving it untouched",
                agent_name,
            )
            return
        try:
            target = get_agent_container(agent_name)
        except Exception as lookup_exc:  # noqa: BLE001
            logger.warning(
                "ent#313: container lookup failed for %s: %s", agent_name, lookup_exc
            )
            return
        if target is not None and not _created_by_this_attempt(
            target, handles.container_floor_ts
        ):
            logger.warning(
                "ent#313: a container named agent-%s exists but predates this "
                "attempt — leaving it untouched",
                agent_name,
            )
            return

    if target is not None:
        try:
            await container_remove(target, force=True)
            logger.info(
                "ent#313: removed the orphaned container for %s after a failed "
                "creation",
                agent_name,
            )
        except Exception as remove_exc:  # noqa: BLE001
            # Leave the Redis keyspace alone: the container is still up, so the
            # slot ZSET is not provably idle.
            logger.warning(
                "ent#313: could not remove the orphaned container for %s — it "
                "needs manual `docker rm -f agent-%s`: %s",
                agent_name,
                agent_name,
                remove_exc,
            )
            return

    # Reached only when the container is provably gone (removed just now, or
    # never created). #1560: the keyspace is name-keyed and TTL-less, so a
    # later agent reusing this name would otherwise inherit stale breaker
    # verdicts and be fast-failed as unhealthy without ever being contacted.
    try:
        await clear_agent_runtime_state(agent_name)
    except Exception as clear_exc:  # noqa: BLE001
        logger.warning(
            "ent#313: Redis state clear failed for %s: %s", agent_name, clear_exc
        )


def _release_ephemeral_on_no_docker(handles: _RollbackHandles) -> None:
    """The docker-unavailable else-branch cleanup: release the ephemeral quota
    slot and abandon a prepared model source (ent#1597). The MCP key and git-config reservation are
    deliberately NOT rolled back here (a pre-existing, preserved leak)."""
    # trinity-enterprise#69 (review M2): release the quota reservation on
    # the Docker-unavailable path too — otherwise repeated attempts during
    # an outage consume the owner's ghost quota for the counter TTL.
    # trinity-enterprise#1597: a create prepared on the model source is
    # abandoned here too, so the provider queues its key's revoke.
    if handles.model_source_prepared:
        model_source_provider.abandon_create(handles.agent_name)
    if handles.ephemeral_slot_reserved and handles.ephemeral_owner_id is not None:
        try:
            ephemeral_service.release_ephemeral_slot(handles.ephemeral_owner_id)
        except Exception as cleanup_exc:
            logger.warning(
                "Failed to release ephemeral quota slot for %s (no docker): %s",
                handles.agent_name,
                cleanup_exc,
            )


def agent_name_is_taken(name: str) -> bool:
    """True when `name` is claimed by a live, soft-deleted, or container-only
    agent — the exact predicate the create path refuses on with
    409 "Agent already exists".

    Exported so a caller that catches that 409 can tell "the agent really is
    there" from the create path's OTHER 409s (#1664 volume-base still owned,
    #1667 unclaimed leftover volume, fork-destination in use), which look
    identical by status code but mean the agent was NOT created (#1790).
    Sharing one predicate is the point: a copy would drift the moment a new
    claim source is added here.
    """
    return bool(
        get_agent_by_name(name)
        or db.get_agent_owner(name)
        or db.is_agent_name_reserved(name)
    )


def _check_name_availability(config: AgentConfig, current_user: User):
    """Refuse a name already taken (#834 existence guard, incl. soft-deleted) or
    whose data volumes another agent still owns after a rename (#1664). Both
    raise 409 before any side effect, with a sentence that says why and what
    to do (#4889 ruling 2).

    #4889 ruling 1: a name held by a soft-deleted agent this caller may manage
    (its owner, or an admin) is NOT refused — the returned claim is
    `reusable`, and the create path moves that agent to an archive name
    (`name_claims.free_deleted_name`) once its own pre-gates have passed.

    The answer comes from `name_claims.classify_name`, the one predicate the
    deploy/apply previews read too, so a dry run cannot say `valid` where this
    refuses (ruling 3). It still covers every source the old check did: a live
    or soft-deleted ownership row (#834 — without it the INSERT hits the UNIQUE
    constraint after the container exists), another row's pinned volume base
    (#1664 — a new agent would boot on the renamed agent's home volume, a
    cross-tenant credential disclosure), and a container with no row.
    """
    from . import name_claims

    # Ghosts are volume-less and server-suffixed: no volume-base read on the
    # burst-spawn path, and never a reuse (a ghost name is never a person's).
    claim = name_claims.classify_name(
        config.name, current_user, ephemeral=bool(config.ephemeral))
    if claim.refused:
        raise claim.http_error()
    return claim


def _enforce_role_quota(config: AgentConfig, current_user: User) -> None:
    """QUOTA-001 per-role agent quota (429). Ephemeral agents have their OWN
    quota (reserved atomically just before the docker block), so they bypass
    this durable-agent limit."""
    # Agent quota enforcement: per-role limits (QUOTA-001).
    # Ephemeral agents have their OWN quota (atomic reservation just before
    # the docker block) — counting ghosts against the durable quota would
    # starve the burst-parallelism use case (trinity-enterprise#69).
    max_agents = get_agent_quota_for_role(current_user.role) if not config.ephemeral else 0
    if max_agents > 0:
        owned = db.get_agents_by_owner(current_user.username)
        # System agents don't count toward user quota
        non_system = [a for a in owned if not (db.get_agent_owner(a) or {}).get("is_system")]
        if len(non_system) >= max_agents:
            raise HTTPException(
                status_code=429,
                detail={
                    "error": f"Agent quota exceeded. You have {len(non_system)}/{max_agents} agents. "
                             f"Delete an agent to create a new one.",
                    "code": "QUOTA_EXCEEDED",
                    "current": len(non_system),
                    "limit": max_agents
                }
            )


def _mint_agent_mcp_key(config: AgentConfig, current_user: User) -> tuple[object, str]:
    """Mint the agent-scoped Trinity MCP API key (best-effort; None on failure).
    Returns `(agent_mcp_key, trinity_mcp_url)`. The key is a rollback handle —
    minted here (before the container) and rolled back in the except."""
    # Phase: Agent-to-Agent Collaboration
    # Generate agent-scoped MCP API key for Trinity MCP access
    agent_mcp_key = None
    trinity_mcp_url = os.getenv('TRINITY_MCP_URL', 'http://mcp-server:8080/mcp')
    try:
        agent_mcp_key = db.create_agent_mcp_api_key(
            agent_name=config.name,
            owner_username=current_user.username,
            description=f"Auto-generated Trinity MCP key for agent {config.name}"
        )
        if agent_mcp_key:
            logger.info(f"Created MCP API key for agent {config.name}: {agent_mcp_key.key_prefix}...")
    except Exception as e:
        logger.warning(f"Failed to create MCP API key for agent {config.name}: {e}")
    return agent_mcp_key, trinity_mcp_url


def _reserve_ephemeral_slot(
    config: AgentConfig, current_user: User
) -> tuple[bool, Optional[int]]:
    """trinity-enterprise#69: atomic ephemeral quota reservation (Redis
    INCR-with-cap; DB-count fallback when Redis is down). Returns
    `(ephemeral_slot_reserved, ephemeral_owner_id)` — the two rollback handles
    the except/else paths release."""
    ephemeral_slot_reserved = False
    ephemeral_owner_id = None
    if config.ephemeral:
        owner_row = db.get_user_by_username(current_user.username)
        ephemeral_owner_id = (owner_row or {}).get("id") if isinstance(owner_row, dict) else getattr(owner_row, "id", None)
        if ephemeral_owner_id is None:
            raise HTTPException(status_code=500, detail="Could not resolve owner for ephemeral quota")
        eph_cap = get_ephemeral_agent_quota()
        if not ephemeral_service.try_reserve_ephemeral_slot(ephemeral_owner_id, eph_cap):
            raise HTTPException(
                status_code=429,
                detail={
                    "error": f"Ephemeral agent quota exceeded ({eph_cap} live ghosts per owner).",
                    "code": "ephemeral_quota_exceeded",
                    "limit": eph_cap,
                },
            )
        ephemeral_slot_reserved = True
    return ephemeral_slot_reserved, ephemeral_owner_id


async def create_agent_internal(
    config: AgentConfig,
    current_user: User,
    request: Optional[Request] = None,
    skip_name_sanitization: bool = False,
    ws_manager=None,
    adopt_existing_workspace: bool = False,
    allow_unforked_pull_only: bool = False,
    memory_ceiling: Optional[str] = None,
) -> AgentStatus:
    """
    Internal function to create an agent.

    Used by both the API endpoint and system deployment.

    `memory_ceiling` (trinity-enterprise#1416) caps the memory limit the
    template declares; it never raises one. Only the first-run seeders pass it.

    `request` is optional: the HTTP request object is not dereferenced anywhere
    in this function, so boot-time / background callers with no live request
    (e.g. the Cornelius first-run seeder, ent#107) pass `request=None`.

    CRED-002: Credentials are no longer auto-injected during creation.
    They are added after creation via inject_credentials endpoint or
    imported from .credentials.enc on startup.

    Args:
        config: Agent configuration
        current_user: Authenticated user
        request: FastAPI request object
        skip_name_sanitization: If True, don't sanitize the name (used when name is pre-validated)
        ws_manager: Optional WebSocket manager for broadcasts
        adopt_existing_workspace: #1667 — allow mounting a workspace volume that
            ALREADY exists instead of refusing it (409). Only deploy-local
            (#950) may pass True: it pre-populates the volume with the template
            before calling here, so for it a pre-existing volume is expected
            rather than a stranger's leftover. Deliberately a function kwarg and
            NOT a field on `AgentConfig` — as an API field, a caller could set
            it and re-open the silent-adopt disclosure this closes.

    Returns:
        AgentStatus of the created agent

    Raises:
        HTTPException: On validation or creation errors
    """
    original_name = config.name
    if not skip_name_sanitization:
        config.name = sanitize_agent_name(config.name)

    if not config.name:
        raise HTTPException(status_code=400, detail="Invalid agent name - must contain at least one alphanumeric character")

    # #4890: instructions given at creation reach CLAUDE.md or the call is
    # refused here, before any side effect — never a success that drops them.
    _check_custom_instructions(config)

    # trinity-enterprise#1350: a ghost never takes the derived default.
    if not config.ephemeral:
        await runtime_catalog.warm_derived_default()

    # trinity-enterprise#591: the template-source bound — the choke point every
    # creation path shares (fork, copy, clone, system-deploy members). Before the
    # ghost pre-gates, which spend a per-parent spawn-rate token.
    await template_source_policy.enforce(request, current_user, config)

    # trinity-enterprise#69: ephemeral "ghost" pre-gates. All BEFORE any side
    # effect (no partial state on refusal). Mutates config.name to the suffixed
    # ghost name; returns the stamped expiry (None for a durable agent).
    ephemeral_expires_at = _apply_ephemeral_pregates(config, current_user)

    # #834 existence guard + #1664 volume-base guard (both 409, pre-side-effect).
    name_claim = _check_name_availability(config, current_user)
    reuse_deleted_name = bool(name_claim is not None and name_claim.reusable)

    # #1667: the gate above covers a volume some ROW still claims (the rename
    # case). This covers the volume NOTHING claims — refuse a leftover workspace
    # volume unless the caller (deploy-local #950) explicitly declares an adopt.
    # Raised HERE, before the docker try-block, so the 409 isn't flattened to a
    # generic 500 (nothing is built yet, so nothing to roll back).
    # #4406: read the Docker client once per create. The guards and the
    # container build below all go by this value, so a reconnect landing
    # between them cannot skip a guard and still build.
    docker_available = bool(docker_service.get_docker_client())
    # #4889: a reusable deleted name still has the deleted agent's volumes, so
    # its guard runs after they are moved to the archive (below).
    if not reuse_deleted_name:
        await _guard_leftover_workspace_volume(
            config, adopt_existing_workspace, docker_available=docker_available
        )

    # #1560: reaching here means the name is free — but `is_agent_name_reserved`
    # only stops matching once the retention purge hard-deletes the row, and the
    # breakers are keyed by name with no TTL. Clear any predecessor's verdict
    # BEFORE the container exists, so nothing races the agent's first heartbeat.
    # Breakers only: no slots exist for a name nothing is running under yet, and
    # the full sweep is reserved for teardown paths.
    clear_agent_breakers(config.name)
    # trinity-enterprise#754: and the last-known skills listing, which teardown
    # already clears — again here because a live read in flight during the
    # delete could have written it back after that clear. Not inside
    # `clear_agent_breakers`: that also runs on every start.
    from services import agent_skills_listing
    agent_skills_listing.forget(config.name)
    # trinity-enterprise#165: and the guardrail-event reporter record, for the
    # same two reasons (a teardown whose fail-open Redis clear failed, or an
    # ingest in flight during the delete writing it back). Its
    # `first_report_at` would otherwise date the new agent's coverage before
    # the agent existed: history it never reported would read as covered.
    from services import guardrail_event_service
    guardrail_event_service.clear_reporter(config.name)

    # QUOTA-001: per-role durable-agent quota (429; ephemeral agents bypass it).
    _enforce_role_quota(config, current_user)

    # SEC-172: Validate base image against allowlist before any Docker operations
    validate_base_image(config.base_image)

    # #4889 ruling 1: the name belongs to a soft-deleted agent this caller may
    # manage. Every cheap pre-gate has passed, so move that agent (record,
    # history and data volumes) to an archive name now; the new agent then
    # inherits nothing of it. Raises (409/503, nothing lost) when it cannot.
    if reuse_deleted_name:
        from . import name_claims
        await name_claims.free_deleted_name(name_claim, current_user)
        await _guard_leftover_workspace_volume(
            config, adopt_existing_workspace, docker_available=docker_available
        )
    await _guard_leftover_side_volumes(config, docker_available=docker_available)

    # Resolve template (github incl. fork-to-own, or local). The whole github
    # phase — including the real fork-to-own GitHub write and its structured
    # FORK_* 4xx errors — stays OUTSIDE the docker try-block below, so those
    # errors are not flattened to a generic 500.
    tr = await _resolve_template(config, current_user, allow_unforked_pull_only=allow_unforked_pull_only)

    # #1187: runtime is final here (request value, possibly overridden by the
    # template). Reject an unknown one now (clear 400) instead of letting the
    # agent container crash-loop on boot when get_runtime() can't resolve it.
    # The `github:` branches already checked a template's declaration before
    # reserving anything; this covers `local:` and a request with no template.
    _check_runtime(config)

    # #2215: the SSH-port allocation moved INTO the docker try-block below (just
    # before the container run) — see the comment there. `config.port` is
    # consumed only by `_create_agent_container`, so nothing between here and
    # there needs it.

    # CRED-002: Credentials are now injected directly into agents after creation
    # via the inject_credentials endpoint, not auto-injected during creation.
    # The agent starts without credentials and they are added via Quick Inject
    # or imported from .credentials.enc files.

    if memory_ceiling:
        _apply_memory_ceiling(config, memory_ceiling)

    # trinity-enterprise#1597 (ruling 3): the model source provider is asked
    # before anything is minted or staged, so a refused create leaves no MCP
    # key, file or row. With no provider this is False and nothing else runs.
    model_source_prepared = await _ask_model_source(config, current_user)
    # ent#1597: one abandon window from the mint to the env build, so a raise in
    # the token-coverage or run-limits code below also abandons a prepared source.
    env_reached = False
    try:
        (
            config_path,
            credentials_path,
            template_volume,
            cred_files_volume,
        ) = _stage_config_files(config, tr.template_data, tr.github_template_path)

        # Phase: Agent-to-Agent Collaboration — mint the agent-scoped MCP key
        # (a rollback handle, rolled back in the except below).
        agent_mcp_key, trinity_mcp_url = _mint_agent_mcp_key(config, current_user)

        # trinity-enterprise#1278: a covered repo takes the broker flag only where
        # the platform PAT would have been baked. Unknown coverage bakes the PAT;
        # the next start's drift check converts the container. The container
        # authenticates its token fetch with the agent key, so no key means no
        # broker.
        #
        # trinity-enterprise#1279: a create read through the app (tier "app") is
        # covered by definition and takes the broker flag; without an agent key it
        # cannot, and the create is refused inside the rollback block below.
        if tr.github_pat_tier == "app":
            tr.git_token_broker = bool(tr.github_repo_for_agent and agent_mcp_key)
        else:
            tr.git_token_broker = github_token_provider.wants_broker(
                coverage=(
                    await github_token_provider.coverage(tr.github_repo_for_agent)
                    if tr.github_repo_for_agent and tr.github_pat_tier == "global" and agent_mcp_key
                    else False
                ),
                carried_flag=False,
                would_bake_pat=bool(tr.github_pat_for_agent),
                has_own_pat=False,
            )
        # trinity-enterprise#1512: the run limits this agent is created with — the
        # caller's (a manifest member's) over the template's, field by field —
        # written only for a caller the guardrails route would let set them.
        _declared_limits = run_limits_policy.merge_declared(tr.declared_run_limits, config.run_limits)
        if _declared_limits and not _run_limits_admitted(current_user):
            logger.warning(
                "run_limits_held_back: %s is created with the default run limits; the "
                "declared ones need the guardrails route's gate (a person, or an agent "
                "holding agents.manage)", config.name)
            _declared_limits = {}
        # Operator ruling 2026-12-05: a declared turn limit below the platform
        # default is raised to it (never refused: a refused build blocks the
        # client), and the create answer says so. Every create — a template, a
        # manifest member, a caller's body — passes this one funnel.
        _limits_raised = run_limits_policy.raised(_declared_limits)
        if _limits_raised:
            logger.info("run_limit_raised_to_default: %s — %s", config.name,
                        run_limits_policy.raised_listing(_limits_raised))
        config.run_limits = run_limits_policy.floored(_declared_limits) or None

        # From here the env build abandons a prepared source itself.
        env_reached = True
        env_vars, auto_assigned_subscription_id, model_source_prepared = (
            await _create_env_with_model_source(config, agent_mcp_key, trinity_mcp_url, tr,
                                                prepared=model_source_prepared)
        )
    except BaseException:
        if model_source_prepared and not env_reached:
            model_source_provider.abandon_create(config.name)
        raise

    # trinity-enterprise#69: atomic ephemeral quota reservation, placed
    # immediately before the docker block so every later failure path releases
    # it via the except/else rollback below.
    try:
        ephemeral_slot_reserved, ephemeral_owner_id = _reserve_ephemeral_slot(
            config, current_user
        )
    except BaseException:
        if model_source_prepared:
            model_source_provider.abandon_create(config.name)
        raise

    # AC #3: assemble the rollback handles the except/else read. Only the
    # orchestrator populates them; each field mirrors a value fixed BEFORE the
    # docker block, so this is byte-identical to reading the locals in place.
    handles = _RollbackHandles(
        agent_name=config.name,
        agent_mcp_key=agent_mcp_key,
        git_instance_id=tr.git_instance_id,
        github_repo_for_agent=tr.github_repo_for_agent,
        ephemeral_slot_reserved=ephemeral_slot_reserved,
        ephemeral_owner_id=ephemeral_owner_id,
        # ent#313: stamped before anything can create a container, so the
        # rollback can tell a container THIS attempt created from one that was
        # already there.
        container_floor_ts=utc_now_iso(),
        # trinity-enterprise#15: staged snapshot dir travels into the rollback
        # so a mid-try failure never strands it.
        copy_staging_dir=(
            tr.copy_snapshot.staging_dir if tr.copy_snapshot else None
        ),
        model_source_prepared=model_source_prepared,
    )

    if docker_available:
        # ent#313: the except-path needs whatever handle we got. It stays None
        # when the failure happens inside container creation itself — the
        # reclaim re-derives it by name under provenance gates.
        created_container = None
        try:
            # trinity-enterprise#1279: an app-tier agent without an agent key
            # cannot fetch its token, and baking the platform PAT instead
            # would hand a working-branch agent the install-wide credential.
            if tr.github_pat_tier == "app" and tr.github_repo_for_agent and not tr.git_token_broker:
                raise HTTPException(
                    status_code=503,
                    detail={
                        "error": (
                            "The agent's platform key could not be issued, and "
                            "an agent reading its repository through the GitHub "
                            "App needs it to fetch git tokens. Retry the create."
                        ),
                        "code": "GITHUB_APP_AGENT_KEY_MISSING",
                    },
                )
            # Persist the resolved PAT as the per-agent PAT (#347) onto the
            # agent_git_config row the reservation above just created. Inside
            # this try so a failure hits the except below and rolls back the
            # reserved row + MCP key. ent#162 — persist ONLY for a deliberate
            # identity (fork-to-own #93 or the creator's per-user PAT), NEVER
            # the `global` tier (Decision 2: keep github_pat_encrypted NULL so
            # propagation keeps reaching it on admin rotation).
            if tr.github_pat_tier in ("fork", "per_user") and tr.github_repo_for_agent:
                if not db.set_agent_github_pat(config.name, tr.github_pat_for_agent):
                    raise RuntimeError(
                        f"failed to persist per-agent GitHub PAT for {config.name}"
                    )

            # trinity-enterprise#15: copy intent — stream the staged snapshot
            # (+ .trinity-initialized marker) into the workspace volume BEFORE
            # the container exists; `_workspace_volume_mount` below then adopts
            # the volume this attempt just created (the #1667 refusal gate
            # already passed pre-try, so no other owner can claim it).
            if tr.copy_snapshot:
                from .deploy import _prepopulate_workspace_from_template
                # Armed BEFORE the call (review F4): `_prepopulate` creates the
                # volume first and can fail mid-stream — an unarmed handle
                # would strand a half-populated volume that 409s the user's
                # retry via the #1667 guard until the orphan sweep. Safe
                # single-flight: the #1667 gate already proved no volume
                # existed pre-try, so anything under this name is ours.
                handles.copy_volume_name = f"agent-{config.name}-workspace"
                await asyncio.to_thread(
                    _prepopulate_workspace_from_template,
                    config.name,
                    Path(tr.copy_snapshot.staging_dir),
                )
                snapshot_import.cleanup_staging(tr.copy_snapshot.staging_dir)
                handles.copy_staging_dir = None

            volumes = await _build_volume_mounts(
                config,
                config_path,
                credentials_path,
                template_volume,
                cred_files_volume,
                tr.template_shared_folders,
                owner_username=current_user.username,
            )
            # #2215: allocate the SSH port HERE — inside the rollback fence and
            # as close to `containers.run` as possible. Two reasons it is not
            # up with the other pre-try resolution steps: (1) the allocator now
            # fails LOUD on a Docker listing fault (a swallowed fault would
            # allocate 2222 over the existing fleet), and a raise before this
            # try would strand the `agent_git_config` reservation
            # `_resolve_template` already wrote — after which every create of
            # that name fails `agent_git_config already exists`, Cornelius's
            # next-boot retry included; (2) the per-port Redis reservation is
            # TTL-bounded (600s), so the ent#15 snapshot prepopulate and the
            # volume builds above must not eat into it. `auto_allocated_port`
            # is captured BEFORE the mutation — captured after it, the gate is
            # always-False and the bind-conflict retry ships dead. Only an
            # auto-allocated port may move between attempts; a caller-pinned
            # port never silently changes (a published port differing from the
            # requested one is a surprise with security texture).
            auto_allocated_port = config.port is None
            if config.port is None:
                config.port = get_next_available_port()
            container = await _run_agent_container_with_port_retry(
                config,
                volumes,
                env_vars,
                current_user,
                ephemeral_expires_at,
                handles,
                auto_allocated_port,
            )
            created_container = container
            agent_status = get_agent_status_from_container(container)
            if tr.copy_snapshot:
                # trinity-enterprise#15: surface snapshot provenance on the
                # create response (the endpoint folds it into the audit entry).
                agent_status.import_snapshot = {
                    "source_repo": tr.copy_snapshot.source_repo,
                    "source_branch": tr.copy_snapshot.source_branch,
                    "head_sha": tr.copy_snapshot.head_sha,
                    "file_count": tr.copy_snapshot.file_count,
                }
            await _broadcast_agent_created(agent_status, ws_manager)
            # trinity-enterprise#705: tell the CALLER how the git mode was decided.
            # Set after the broadcast on purpose: /ws is unfiltered (#918) and the
            # reason names the repo, so it rides the create response only.
            agent_status.git_mode = tr.git_mode_decision
            agent_status.run_limits_raised = _limits_raised or None  # ent#1512
            _register_agent(
                config,
                current_user,
                tr.template_data,
                ephemeral_expires_at,
                auto_assigned_subscription_id,
                declared_model=tr.declared_model,
            )
            if config.run_limits:
                await asyncio.to_thread(_store_declared_run_limits, config.name, config.run_limits)
            # Nothing is assigned to an ephemeral agent, so the fence is not
            # run for one: it would leave a capability audit row for a
            # capability that was neither used nor refused.
            permitted_library_skills = [] if config.ephemeral else (
                await _permitted_library_skills(
                    request, current_user, tr.declared_library_skills, config.name,
                )
            )
            # ent#1173 (AC-2): install a GitHub template's bundled avatar bytes
            # (fetched during _resolve_template). Best-effort — the agent is
            # already registered and fully functional without an avatar.
            if tr.bundled_avatar_bytes and not config.ephemeral:
                try:
                    _gh_installed = _install_bundled_avatar_bytes(config.name, tr.bundled_avatar_bytes)
                except Exception as _e:
                    _gh_installed = False
                    logger.warning(f"[AVATAR-003] Failed to install GitHub avatar for {config.name}: {_e}")
                if _gh_installed:
                    # #4570: the file alone is invisible — `avatar_url` is built
                    # only from a row with a non-empty identity prompt and a
                    # timestamp. Stamp it as KEPT, like the `local:` path
                    # (#4750), so Generate Default Avatars leaves it alone.
                    # Only after a successful install: a URL to a file that was
                    # never written breaks the image instead of showing initials.
                    _stamp_bundled_avatar(config.name, tr.bundled_avatar_prompt)
            library_skill_delivery_owed = await _materialize_agent_files(
                config,
                tr.template_data,
                tr.github_repo_for_agent,
                tr.fork_upstream_repo,
                tr.github_pat_for_agent,
                tr.declared_schedules,
                current_user.username,
                tr.declared_plugins,
                tr.declared_metrics,
                declared_library_skills=permitted_library_skills,
                library_skills_assigned_by_agent=_library_skills_attribution(current_user),
                current_user=current_user,
                request=request,
                # #4890: the library-skills delivery rewrites CLAUDE.md, so on
                # a create that carries instructions it starts after them.
                defer_library_skill_delivery=bool(config.custom_instructions),
            )
        except Exception as e:
            _rollback_failed_creation(handles)
            # ent#313: and the container + its name-keyed Redis state, which the
            # DB/quota rollback above deliberately left to a watchdog that only
            # covers ephemeral agents.
            await _reclaim_failed_creation_container(handles, created_container, e)
            # trinity-enterprise#15: AFTER the container reclaim, so the volume
            # this attempt pre-populated is no longer mounted and its removal
            # keeps the #1667 guard from 409ing the retry.
            _cleanup_copy_artifacts(handles)
            logger.error(f"Failed to create agent {config.name}: {e}")
            if (isinstance(e, HTTPException) and isinstance(e.detail, dict)
                    and e.detail.get("code") == "GITHUB_APP_AGENT_KEY_MISSING"):
                raise
            raise HTTPException(status_code=500, detail="Failed to create agent. Please try again.")
        # #4890: after the rollback fence on purpose. The agent exists whatever
        # happens here, and the answer says plainly whether the instructions
        # reached CLAUDE.md. The delivery never raises.
        if config.custom_instructions:
            verdict = await custom_instructions.deliver_custom_instructions(
                config.name, config.custom_instructions
            )
            # Only this answer carries the verdict: AgentStatus itself has no
            # such key, so every other payload keeps its shape.
            agent_status = AgentCreateStatus(
                **agent_status.model_dump(), custom_instructions_delivery=verdict
            )
        # The skill delivery starts only once the instructions are in
        # CLAUDE.md (validation z9dvuNP3tut); both writes also compare.
        if library_skill_delivery_owed:
            _spawn_library_skill_delivery(config.name)
        return agent_status
    else:
        _release_ephemeral_on_no_docker(handles)
        raise HTTPException(
            status_code=503,
            detail="Docker not available - cannot create agents in demo mode"
        )
