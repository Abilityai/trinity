"""
System deployment routes for the Trinity backend.

Provides endpoints for deploying multi-agent systems from YAML manifests.
"""
import asyncio
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from models import (
    BundledManifestDetail,
    BundledManifestSummary,
    ScheduleResponse,
    User,
    SystemApplyRequest,
    SystemApplyResponse,
    SystemDeployRequest,
    SystemDeployResponse,
)
from database import db
from dependencies import (
    get_current_user,
    require_role,
    require_person,
    reject_agent_principal,
    capability_fence,
)
from routers import tags as tags_router
from services.platform_audit_service import platform_audit_service, AuditEventType
from services.system_service import (
    system_member_names,
    apply_manifest,
    deploy_manifest,
    list_bundled_manifests,
    read_bundled_manifest,
)
from services.docker_utils import container_stop

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/systems", tags=["systems"])


@router.post("/deploy", response_model=SystemDeployResponse, dependencies=[Depends(capability_fence("agents.manage"))])
async def deploy_system(
    body: SystemDeployRequest,
    request: Request,
    current_user: User = Depends(require_role("creator"))
):
    """
    Deploy a multi-agent system from YAML manifest.

    Thin HTTP wrapper over `services.system_service.deploy_manifest`
    (orchestration moved there in trinity-enterprise#124 so the first-run
    seeder can reuse it without importing a router — Invariant #1).

    Best-effort by default (trinity-enterprise#125): a per-agent create failure
    is reported in `failed[]` and the remaining agents still deploy; callers
    must check `status`, not just the HTTP code. `status` is "deployed" (all
    created), "partial" (some failed, HTTP 200), "failed" (none created,
    HTTP 500 with the full report as the body), "valid" (dry_run, no blockers)
    or "invalid" (dry_run, blockers in `failed` — #1841).

    Note that `status` describes AGENT CREATION only: a folder, permission,
    schedule, tag or start failure lands in `warnings[]` while `status` stays
    "deployed" (trinity-enterprise#125), so a caller rendering the outcome must
    surface `warnings` too.

    Args:
        body.manifest: YAML string defining the system
        body.dry_run: If true, validate only without creating agents
        body.strict: If true, abort on the first agent-create failure
            (legacy behavior), preserving the failure's original status code

    Returns:
        SystemDeployResponse with created agents, per-agent failures, and
        configuration summary
    """
    result = await deploy_manifest(
        body.manifest,
        current_user,
        request,
        dry_run=body.dry_run,
        strict=body.strict,
    )

    # Total failure: nothing was created — non-2xx so code-only callers
    # (curl -f) don't read it as success (trinity-enterprise#125).
    if result.status == "failed":
        return JSONResponse(status_code=500, content=result.model_dump())

    return result


@router.post("/apply", response_model=SystemApplyResponse, dependencies=[Depends(require_person)])
async def apply_system(
    body: SystemApplyRequest,
    request: Request,
    current_user: User = Depends(require_role("creator"))
):
    """
    Reconcile a live system to its manifest (trinity-enterprise#695).

    Per declared member: absent -> create, present -> update the declared
    fields in place, present but undeclared -> report as drift. Never
    suffixes, never removes, never restarts an existing member. Thin wrapper
    over `services.system_service.apply_manifest`.

    A sibling of `POST /deploy`, not a `mode` field on it: create mode keeps a
    zero-line diff, and a build without this route answers 405 here instead of
    silently running create (an ignored `mode` field would suffix the fleet).

    Persons only (`require_person`) plus `creator`. On EXISTING agents apply
    reaches permission grants (human-only), other agents' schedules and the
    platform prompt, so deploy's agent-callable `capability_fence` would be a
    back door to all three.

    `dry_run` defaults to TRUE. Status: 200 for `valid` / `invalid` (dry run)
    and `applied` / `partial`; 409 `refused` with any non-retryable blocker,
    503 `refused` with only retryable ones; 500 `failed`. 409, 503 and 500
    carry the full report as the body; 400 (parse/validate, create's own
    text) and 422 (a malformed or over-keyed body) do not.
    """
    result = await apply_manifest(
        body.manifest,
        current_user,
        request,
        dry_run=body.dry_run,
    )

    if not result.dry_run and result.status in ("applied", "partial", "failed"):
        # The run reached execution: one audit row. A refused run changed
        # nothing and writes none (the request log records the attempt).
        try:
            await platform_audit_service.log(
                event_type=AuditEventType.CONFIGURATION,
                event_action="system_apply",
                source="api",
                actor_user=current_user,
                actor_ip=request.client.host if request.client else None,
                target_type="system",
                target_id=result.system_name,
                endpoint=request.scope["path"],
                request_id=getattr(request.state, "request_id", None),
                details={
                    # What happened, never the plan: a create that failed is
                    # not a create, a refused write is not a write.
                    "status": result.status,
                    "created": result._created,
                    "writes": result._writes_ok,
                    "failed": len(result.failed),
                },
            )
        except Exception as e:  # noqa: BLE001 — the writes already happened
            logger.warning(f"system_apply audit write failed for '{result.system_name}': {e}")
            result.warnings.append(
                "The changes were applied, but the platform audit record could not be written."
            )
        # The same thin trigger the tags API emits, identifiers only (#918,
        # #305): a created member's `agent_created` broadcast fires before its
        # tags exist, so a listener refreshing on it alone would miss them.
        for name in result._tags_written:
            await tags_router._broadcast_tags_changed(name)

    if result.status == "refused":
        retryable_only = all(b.retryable for b in result.blockers)
        return JSONResponse(
            status_code=503 if retryable_only else 409, content=result.model_dump()
        )
    if result.status == "failed":
        return JSONResponse(status_code=500, content=result.model_dump())
    return result


@router.get("")
async def list_systems(current_user: User = Depends(get_current_user)):
    """
    List deployed systems (#4129): one entry per system tag carried by an
    agent the caller can access, with the agents that carry it.

    The tag is what deploy and apply write to record membership; a name is
    never split at a hyphen, so a `naming: bare` system lists under its own
    name and `content-writer` does not invent a `content` system. A stored
    system tag looks like any other tag, so a tag is listed only with evidence
    that it is a system: the `system_registry` row deploy and apply write, or,
    for a system written before that record existed, the auto-created system
    view for it, a `system_apply` audit row naming it, or at least TWO carriers
    named `<tag>-*`. One such carrier is not evidence: an agent `warehouse-ops`
    given the role tag `warehouse` looks exactly like a one-member prefixed
    system, and only the record can tell them apart. A plain tag (`prod`, a
    manifest's `default_tags`) is not listed.
    """
    try:
        # Import here to avoid circular dependency
        from routers.agents import get_accessible_agents
        from services.system_service import SYSTEM_VIEW_AUTO_DESCRIPTION
        from utils.helpers import parse_iso_timestamp, to_utc_iso

        agents = get_accessible_agents(current_user)
        try:
            names = [a['name'] for a in agents]
            tags_by_agent = (db.get_tags_for_agents(names) or {}) if names else {}
        except Exception:
            logger.exception("list_systems: agent tag read failed")
            raise HTTPException(status_code=503,
                                detail="Systems could not be listed: agent tags could not be read. Retry.")

        # Members are the roster agents that CARRY the tag (members ⊆ roster).
        groups: dict = {}
        for agent in agents:
            for tag in tags_by_agent.get(agent['name']) or []:
                groups.setdefault(tag, []).append(agent)

        try:
            proven = set(await asyncio.to_thread(db.get_recorded_systems, list(groups)) or ())
            # Legacy fallback for systems deployed before the record: two or more
            # prefixed carriers. One is the shape of a role tag that equals an
            # agent-name prefix, so it proves nothing.
            proven |= {t for t, members in groups.items()
                       if sum(a['name'].startswith(f"{t}-") for a in members) >= 2}
            pending = [t for t in groups if t not in proven]
            if pending:
                for view in db.list_all_system_views() or []:
                    view_tags = {str(x).lower().strip() for x in (view.filter_tags or [])}
                    for t in pending:
                        if t in view_tags and view.description == SYSTEM_VIEW_AUTO_DESCRIPTION.format(system_name=t):
                            proven.add(t)
            for t in [t for t in pending if t not in proven]:
                offset = 0
                while True:
                    rows = db.get_audit_entries(event_type=AuditEventType.CONFIGURATION.value,
                                                target_type="system", target_id=t,
                                                limit=100, offset=offset)
                    if any(r.get('event_action') == "system_apply" for r in rows):
                        proven.add(t)
                        break
                    if len(rows) < 100:
                        break
                    offset += 100
        except Exception:
            logger.exception("list_systems: system evidence read failed")
            raise HTTPException(status_code=503,
                                detail="Systems could not be listed: system records, system views or the audit log could not be read. Retry.")

        systems = []
        for name in sorted(proven):
            members = groups[name]
            created = []
            for a in members:
                c = a.get('created')
                if isinstance(c, str):
                    c = parse_iso_timestamp(c)
                if c:
                    created.append(to_utc_iso(c))
            systems.append({
                "name": name,
                "agents": [{"name": a['name'], "status": a.get('status', 'unknown'),
                            "template": a.get('template')} for a in members],
                "agent_count": len(members),
                "created_at": min(created) if created else None,
            })

        # Newest first (earliest member's `created`), name order on a tie.
        systems.sort(key=lambda s: s['created_at'] or '', reverse=True)

        return {"systems": systems}

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Failed to list systems: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to list systems ({e.__class__.__name__} — details in backend logs)")


# ============================================================================
# Bundled-manifest catalog (ent#126)
#
# ⚠️ Invariant #4 — BOTH routes must stay above the parameterized routes below,
# and for TWO separate collisions:
#   * `GET /manifests` would otherwise be captured by `GET /{system_name}` and
#     404 as "system 'manifests' not found" — a silent, plausible-looking failure.
#   * `GET /manifests/manifest` would otherwise be captured by
#     `GET /{system_name}/manifest` with system_name="manifests".
# Both collisions are covered by real request tests in
# tests/unit/test_ent126_manifest_catalog.py.
#
# Naming adjacency worth knowing: `/api/systems/manifests` (this bundled catalog)
# and `/api/systems/{name}/manifest` (export a DEPLOYED system as YAML) read
# alike and are unrelated.
#
# `require_role("creator")` mirrors POST /deploy rather than the looser
# get_current_user on the neighbouring list/get routes: a surface you cannot act
# on should not be advertised, and require_role also rejects connector principals.
# ============================================================================

@router.get("/manifests", response_model=list[BundledManifestSummary])
async def list_manifests(
    current_user: User = Depends(require_role("creator"))
):
    """
    List the system manifests bundled in `config/manifests/`.

    Read-only. Fail-soft per file: a manifest that cannot be parsed, validated or
    read is returned with `valid: false` and a short `reason` rather than failing
    the whole listing — one bad file must not hide the others.

    `valid: true` means parse + validate + the same side-effect-free
    template/resource preflight the dry-run uses all passed. It still cannot
    promise a `github:`-template manifest deploys, because those are not probed.
    """
    return list_bundled_manifests()


@router.get("/manifests/{manifest_id}", response_model=BundledManifestDetail)
async def get_manifest(
    manifest_id: str,
    current_user: User = Depends(require_role("creator"))
):
    """
    Read one bundled manifest's YAML, for loading into the install editor.

    A malformed id is 400; an unknown one is 404.
    """
    try:
        return read_bundled_manifest(manifest_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except FileNotFoundError:
        raise HTTPException(
            status_code=404, detail=f"Bundled manifest '{manifest_id}' not found"
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Failed to read bundled manifest '{manifest_id}': {e}")
        raise HTTPException(
            status_code=500, detail=f"Failed to read bundled manifest ({e.__class__.__name__} — details in backend logs)"
        )


@router.get("/{system_name}")
async def get_system(
    system_name: str,
    current_user: User = Depends(get_current_user)
):
    """
    Get system details with all agents.

    Returns detailed information about a system including all its agents,
    permissions, folders, and schedules.
    """
    try:
        from routers.agents import get_accessible_agents

        # Get all agents user can access
        agents = get_accessible_agents(current_user)

        # Filter agents by system prefix
        # #2373: membership by TAG (deploy records it), prefix only as a
        # narrowed fallback. `startswith(f"{system_name}-")` also captured every
        # agent of a system named `acme-extra` — including on `restart`, which
        # stops and starts containers.
        _members = set(system_member_names(system_name, [a['name'] for a in agents]))
        system_agents = [agent for agent in agents if agent['name'] in _members]

        if not system_agents:
            raise HTTPException(
                status_code=404,
                detail=f"System '{system_name}' not found or no accessible agents"
            )

        # Get detailed info for each agent
        accessible = {a['name'] for a in agents}
        detailed_agents = []
        for agent in system_agents:
            agent_detail = {
                "name": agent['name'],
                "status": agent.get('status', 'unknown'),
                "template": agent.get('template'),
                "created_at": agent.get('created_at')
            }

            # Additional details, each in its OWN `try` (#4128): one shared
            # `try` let the first raise hide the other two keys, and
            # `db.get_agent_permissions` / `db.get_agent_folder_config` do not
            # exist on the facade, so all three were absent for every member.
            # Same reads as apply's snapshot: `get_permitted_agents` and
            # `get_shared_folder_config` (a pydantic row, read by attribute).
            try:
                # Targets narrowed to the caller's accessible roster, exactly
                # what `GET /api/agents/{name}/permissions` shows the same caller.
                agent_detail["permissions"] = sorted(
                    t for t in db.get_permitted_agents(agent['name']) if t in accessible
                )
            except Exception as e:
                logger.warning(f"Failed to get permissions for agent {agent['name']}: {e}")

            try:
                folder_config = db.get_shared_folder_config(agent['name'])
                if folder_config is not None:
                    agent_detail["folders"] = {
                        "expose": bool(folder_config.expose_enabled),
                        "consume": bool(folder_config.consume_enabled)
                    }
            except Exception as e:
                logger.warning(f"Failed to get folders for agent {agent['name']}: {e}")

            try:
                # #2373: `db.get_agent_schedules` DOES NOT EXIST — the facade
                # exposes `list_agent_schedules`, and `database.py` deliberately
                # has no `__getattr__` fallback. The AttributeError was swallowed
                # by the `except Exception` below, so every response omitted
                # `schedules` for every agent and logged one warning each, while
                # `tests/test_systems.py` never asserted on the key. Exactly the
                # failure mode the db facade's own comment warns about.
                # PROJECTED, never the raw rows. `list_agent_schedules` returns
                # whole `db_models.Schedule` objects and this route declares no
                # `response_model`, so FastAPI would serialize every column —
                # including `webhook_token`, the bearer credential for the
                # UNAUTHENTICATED `POST /api/webhooks/{token}`, and
                # `webhook_secret_encrypted`. `db_models.py:182-189` states that
                # neither is ever surfaced in an API response model, and
                # `ScheduleResponse` deliberately omits all four.
                #
                # The route is `get_current_user` + `get_accessible_agents`, so
                # without this any chat-level shared `role: user` received
                # schedule-trigger credentials for every member agent. Fixing
                # the long-broken `schedules` key is what made a three-year
                # no-op reachable, so the projection lands in the same change.
                #
                # Projected through the RESPONSE MODEL rather than a hand-picked
                # dict: a dict is a second field list, free to drift from the one
                # every other schedule surface uses. Precedent:
                # `get_agent_schedule_names` (#2161) projects for the same reason.
                agent_detail["schedules"] = [
                    ScheduleResponse.model_validate(s, from_attributes=True).model_dump()
                    for s in db.list_agent_schedules(agent['name'])
                ]

            except Exception as e:
                logger.warning(f"Failed to get schedules for agent {agent['name']}: {e}")

            detailed_agents.append(agent_detail)

        return {
            "name": system_name,
            "agent_count": len(detailed_agents),
            "agents": detailed_agents
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Failed to get system '{system_name}': {e}")
        raise HTTPException(status_code=500, detail=f"Failed to get system ({e.__class__.__name__} — details in backend logs)")


@router.post("/{system_name}/restart")
async def restart_system(
    system_name: str,
    request: Request,
    current_user: User = Depends(require_role("creator"))
):
    """
    Restart all agents in a system. Human-only.

    Stops and starts every member. Useful after configuration changes.

    #2373, role gate: it was bare `get_current_user` — below the gate on
    `POST /deploy` and below even the READ-ONLY bundled-catalog routes — so any
    authenticated principal, including `role: user`, could stop and start every
    container in any system whose agents it could see. A mutating fleet-wide
    verb under a lighter gate than the catalog it reads is an oversight, not a
    decision.

    #2373 review, agent principals: `require_role` does NOT reject them, and an
    earlier version of this docstring claimed it did. It rejects CONNECTOR
    principals only, and its own docstring says the omission is deliberate —
    `require_role("creator")` on `POST /api/agents` is what makes ent#69 Part 2
    agent-spawned creation work, so a blanket rejection there would break ghost
    spawning. Do not "fix" `require_role`.

    So the rejection belongs here, and it is not merely a wider gate — it
    closes a BYPASS. The per-agent equivalents (`POST /agents/{name}/start`,
    `/stop`, `/delete`) each call `enforce_agent_spawn_scope`, so an
    agent-scoped caller may only start or stop agents it actually SPAWNED
    (name *and* key id). This route loops every member calling `container_stop`
    + `start_agent_internal` with no per-member check at all — so reaching it
    with an agent key performs, in bulk and unscoped, exactly the operation
    that is spawn-scoped one at a time. On a default admin-owned install an
    agent key resolves to its owner carrying the owner's role, so
    `require_role("creator")` alone admits every agent in the fleet
    (trinity-ops-agent#232 class).

    Scoping per member was considered and rejected for this PR: a system whose
    every member the caller spawned is a near-empty set, so it would be a
    strange capability rather than a useful one. If an agent-driven restart is
    ever wanted, it needs its own design.
    """
    reject_agent_principal(current_user)

    try:
        from routers.agents import get_accessible_agents, start_agent_internal
        from services.docker_service import get_agent_container

        # Get all agents user can access
        agents = get_accessible_agents(current_user)

        # Filter agents by system prefix
        # #2373: membership by TAG (deploy records it), prefix only as a
        # narrowed fallback. `startswith(f"{system_name}-")` also captured every
        # agent of a system named `acme-extra` — including on `restart`, which
        # stops and starts containers.
        _members = set(system_member_names(system_name, [a['name'] for a in agents]))
        system_agents = [agent for agent in agents if agent['name'] in _members]

        if not system_agents:
            raise HTTPException(
                status_code=404,
                detail=f"System '{system_name}' not found or no accessible agents"
            )

        restarted = []
        failed = []

        for agent in system_agents:
            agent_name = agent['name']
            try:
                # Stop agent
                if agent.get('status') == 'running':
                    container = get_agent_container(agent_name)
                    if container:
                        await container_stop(container)
                        logger.info(f"Stopped agent '{agent_name}' for system restart")

                # Start agent (with Trinity injection)
                await start_agent_internal(agent_name)
                restarted.append(agent_name)
                logger.info(f"Restarted agent '{agent_name}' for system '{system_name}'")

            except Exception as e:
                logger.error(f"Failed to restart agent '{agent_name}': {e}")
                failed.append(agent_name)

        return {
            "restarted": restarted,
            "failed": failed
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Failed to restart system '{system_name}': {e}")
        raise HTTPException(status_code=500, detail=f"Failed to restart system ({e.__class__.__name__} — details in backend logs)")


@router.get("/{system_name}/manifest", response_class=PlainTextResponse)
async def get_system_manifest(
    system_name: str,
    naming: Optional[str] = None,
    current_user: User = Depends(get_current_user)
):
    """
    Export system as YAML manifest.

    Generates a YAML manifest from the current system configuration.
    Useful for backup, documentation, or replicating systems.
    """
    try:
        from routers.agents import get_accessible_agents
        from services.system_service import export_manifest

        # Get all agents user can access
        agents = get_accessible_agents(current_user)

        # Filter agents by system prefix
        # #2373: membership by TAG (deploy records it), prefix only as a
        # narrowed fallback. `startswith(f"{system_name}-")` also captured every
        # agent of a system named `acme-extra` — including on `restart`, which
        # stops and starts containers.
        _members = set(system_member_names(system_name, [a['name'] for a in agents]))
        system_agents = [agent for agent in agents if agent['name'] in _members]

        if not system_agents:
            raise HTTPException(
                status_code=404,
                detail=f"System '{system_name}' not found or no accessible agents"
            )

        # Export manifest. trinity-enterprise#1030: `?naming=prefixed|bare`
        # overrides; absent, the exporter infers it from the members' names.
        try:
            yaml_content = export_manifest(
                system_name, system_agents, naming=naming, viewer=current_user)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        return yaml_content

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Failed to export manifest for system '{system_name}': {e}")
        raise HTTPException(status_code=500, detail=f"Failed to export manifest ({e.__class__.__name__} — details in backend logs)")
