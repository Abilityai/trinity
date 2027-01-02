"""
Async-safe Docker operations.

Wraps blocking Docker SDK calls in ThreadPoolExecutor to prevent
event loop blocking. All Docker operations in async contexts MUST
use these functions instead of calling the Docker SDK directly.

Reference: src/backend/routers/telemetry.py (existing correct pattern)
Issue: https://github.com/abilityai/trinity/issues/42
"""
import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Set

import docker

from services import docker_service

logger = logging.getLogger(__name__)

# Shared executor - limited to 4 workers to avoid overwhelming Docker daemon
# This matches the pattern in telemetry.py
_docker_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="docker-")


def _invalidate_agent_stats_for(container) -> None:
    """#73: drop the per-agent live-stats cache for this container's agent.

    docker_utils is the chokepoint for nearly every container lifecycle op
    (stop/start/remove/rename), so invalidating here — rather than in
    individual router handlers — drops the stale stats entry immediately for
    the paths that go through these primitives (UI, ops restart, deploy,
    subscription re-assign, system restart) instead of waiting out the cache
    TTL. The one deliberate exception is the Operating Room emergency-stop fast
    path (routers/ops.py:_stop_agent_container), which calls container.stop()
    directly in a thread pool for parallel shutdown and so relies on the cache
    TTL (<=12s) rather than explicit invalidation — an accepted bound on an
    already-coarse gauge.

    Best-effort by design:
    - a lazy import breaks the docker_utils -> agent_service import cycle
      (agent_service modules import docker_utils);
    - the agent name is read from the `trinity.agent-name` label, falling back
      to the `agent-{name}` container-name convention; non-agent containers
      yield None and are skipped;
    - any failure is logged and swallowed — cache invalidation must never break
      the container operation it follows.
    """
    try:
        labels = getattr(container, "labels", None) or {}
        agent_name = labels.get("trinity.agent-name")
        if not agent_name:
            cname = getattr(container, "name", "") or ""
            if cname.startswith("agent-"):
                agent_name = cname[len("agent-"):]
        if not agent_name:
            return
        # Lazy import: docker_utils <- agent_service would otherwise be circular.
        from services.agent_service.stats import invalidate_agent_stats_cache
        invalidate_agent_stats_cache(agent_name)
    except Exception as exc:  # never let cache invalidation break a lifecycle op
        # warning (not debug): a per-call miss is harmless, but a SYSTEMATIC
        # failure here (e.g. the lazy import regressing) would silently no-op
        # every invalidation fleet-wide, visible only as <=TTL stale stats.
        logger.warning("stats-cache invalidation skipped: %s", exc)


# =============================================================================
# Container Operations
# =============================================================================

async def run_blocking(fn, *args):
    """Run a blocking, Docker-touching callable on the Docker executor.

    For a sync function that cannot be made async cheaply — one that mixes a
    Docker listing with other sync reads. Awaited from a background loop, it
    keeps that work off the event loop (#4674) without borrowing the default
    executor the request handlers share."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_docker_executor, lambda: fn(*args))


async def container_stop(container, timeout: int = 10) -> None:
    """Stop a container without blocking the event loop.

    Args:
        container: Docker container object
        timeout: Seconds to wait before killing (default 10)
    """
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(_docker_executor, lambda: container.stop(timeout=timeout))
    _invalidate_agent_stats_for(container)  # #73


async def container_remove(container, force: bool = False) -> None:
    """Remove a container without blocking the event loop.

    Args:
        container: Docker container object
        force: Force removal even if running
    """
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(_docker_executor, lambda: container.remove(force=force))
    _invalidate_agent_stats_for(container)  # #73


async def container_start(container) -> None:
    """Start a container without blocking the event loop.

    Args:
        container: Docker container object
    """
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(_docker_executor, container.start)
    _invalidate_agent_stats_for(container)  # #73


async def container_reload(container) -> None:
    """Reload container attributes without blocking the event loop.

    Args:
        container: Docker container object
    """
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(_docker_executor, container.reload)


async def container_stats(container, stream: bool = False) -> Dict[str, Any]:
    """Get container stats without blocking the event loop.

    Args:
        container: Docker container object
        stream: If False, return single stats snapshot (default False)
    """
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(
        _docker_executor,
        lambda: container.stats(stream=stream)
    )


async def container_rename(container, new_name: str) -> None:
    """Rename a container without blocking the event loop.

    Args:
        container: Docker container object
        new_name: New name for the container
    """
    # #73: capture the OLD agent identity BEFORE the rename — the freed name is
    # what must be evicted (a reused name must not serve the renamed-away
    # agent's stale stats). The container's label/name still reflect the old
    # value here.
    _invalidate_agent_stats_for(container)
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(_docker_executor, lambda: container.rename(new_name))


async def container_get(container_id: str) -> Any:
    """Get a container by ID/name without blocking the event loop.

    Args:
        container_id: Container ID or name

    Returns:
        Container object

    Raises:
        docker.errors.NotFound: If container doesn't exist
    """
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(
        _docker_executor,
        lambda: docker_service.get_docker_client().containers.get(container_id),
    )


async def agent_container_states_async() -> Optional[Dict[str, str]]:
    """Async form of ``docker_service.agent_container_states`` (#2196).

    The tri-state semantics are the leaf's: a mapping (possibly empty) means
    Docker answered; ``None`` means it could not be asked.

    Exists because the Workspace roster is served from an ``async def`` route,
    and this module's contract is mandatory there — a synchronous Docker read on
    the event loop stalls every other request in the worker, including live
    ``/chat/stream`` SSE for unrelated clients. Running it on the shared 4-worker
    executor also bounds what concurrent sign-ins can do to the daemon.

    The import is function-local **on purpose**: ``client_portal`` and the tests
    around it patch ``sys.modules["services.docker_service"]``, and only the
    ``from x import y`` form resolves through ``sys.modules`` at call time (an
    ``import x.y as m`` alias binds the package attribute, which a stubbed suite
    makes a different object).
    """
    from services.docker_service import agent_container_states
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(_docker_executor, agent_container_states)


async def agent_container_runtimes_async() -> Optional[Dict[str, str]]:
    """Async form of ``docker_service.agent_container_runtimes`` (ent#403).

    The batch runtime read the Workspace roster projects onto its model control.
    Same tri-state semantics, same executor bound and the same function-local
    import rule as the state pair above — only the ``from x import y`` form
    resolves through ``sys.modules`` at call time, which is what a suite that
    stubs ``services.docker_service`` depends on.
    """
    from services.docker_service import agent_container_runtimes
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(_docker_executor, agent_container_runtimes)


async def agent_container_runtime_labels_async() -> Optional[Dict[str, Optional[str]]]:
    """Async form of ``docker_service.agent_container_runtime_labels`` (#2572).

    The label-STRICT batch read: ``{agent_name: label_or_None}``, ``None`` when
    Docker could not be asked. Same tri-state semantics, same executor bound and
    the same function-local-import rule as the pairs above — only the
    ``from x import y`` form resolves through ``sys.modules`` at call time,
    which is what a suite that stubs ``services.docker_service`` depends on.
    """
    from services.docker_service import agent_container_runtime_labels
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(_docker_executor, agent_container_runtime_labels)


async def agent_container_state_async(name: str) -> Optional[str]:
    """Async form of ``docker_service.agent_container_state`` (#2196).

    Single-agent, so one agent's page (or one chat turn) never pays a
    fleet-scale read — see #2160. Same function-local-import rule as above.
    """
    from services.docker_service import agent_container_state
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(_docker_executor, agent_container_state, name)


async def agent_runtime_async(name: str) -> str:
    """Async form of ``docker_service.get_agent_runtime`` (ent#403).

    Single-agent, so one agent's page never pays a fleet-scale read (#2160).
    The leaf never raises and falls back to ``"claude-code"`` on any failure;
    same function-local-import rule as the pairs above.
    """
    from services.docker_service import get_agent_runtime
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(_docker_executor, get_agent_runtime, name)


async def read_agent_runtime_async(name: str) -> Optional[str]:
    """Async form of ``docker_service.read_agent_runtime``: None when it cannot
    be read (trinity-enterprise#1621). Same function-local-import rule as above."""
    from services.docker_service import read_agent_runtime
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(_docker_executor, read_agent_runtime, name)


# =============================================================================
# Image Operations
# =============================================================================

async def image_get(name: str) -> Any:
    """Get an image without blocking the event loop.

    Args:
        name: Image reference — tag (e.g. ``trinity-agent-base:latest``) or ID

    Returns:
        Image object

    Raises:
        docker.errors.ImageNotFound: If the image doesn't exist
    """
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(
        _docker_executor, lambda: docker_service.get_docker_client().images.get(name)
    )


# =============================================================================
# Network Operations
# =============================================================================

async def network_get(name: str) -> Any:
    """Get a network without blocking the event loop.

    Args:
        name: Network name (e.g. ``trinity-agent-network``)

    Returns:
        Network object

    Raises:
        docker.errors.NotFound: If the network doesn't exist
    """
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(
        _docker_executor, lambda: docker_service.get_docker_client().networks.get(name)
    )


# =============================================================================
# Volume Operations
# =============================================================================

async def volume_get(name: str) -> Any:
    """Get a volume without blocking the event loop.

    Args:
        name: Volume name

    Returns:
        Volume object

    Raises:
        docker.errors.NotFound: If volume doesn't exist
    """
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(
        _docker_executor, lambda: docker_service.get_docker_client().volumes.get(name)
    )


async def volume_create(name: str, labels: Optional[Dict[str, str]] = None) -> Any:
    """Create a volume without blocking the event loop.

    Args:
        name: Volume name
        labels: Optional labels dict

    Returns:
        Created volume object
    """
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(
        _docker_executor,
        lambda: docker_service.get_docker_client().volumes.create(name=name, labels=labels or {})
    )


async def volume_remove(volume, force: bool = False) -> None:
    """Remove a volume without blocking the event loop.

    Args:
        volume: Volume object
        force: Pass ``force=True`` to the SDK (ignores a missing volume; an
            in-use volume still raises ``APIError`` 409 — Docker never force-
            removes a volume referenced by a live container).
    """
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(_docker_executor, lambda: volume.remove(force=force))


# =============================================================================
# Agent Volume Reclamation (#1581)
# =============================================================================
#
# `agent-{name}-workspace|public|shared` volumes are created in the agent
# lifecycle but were removed by NOTHING — soft-delete keeps them (recovery
# window), and the #834 retention hard-purge deleted the DB rows only, leaking
# the volumes forever. These helpers are the missing teardown, DOUBLE-GUARDED so
# a bug can never destroy a live/durable agent's data: a volume is removable for
# `agent_name` only when its name is EXACTLY one of the three expected names AND
# its `trinity.agent-name` label matches AND its `trinity.platform` label is an
# agent-data platform. Any mismatch/missing-label refuses (fail-closed).

_AGENT_VOLUME_SUFFIXES = ("workspace", "public", "shared")
_AGENT_VOLUME_PLATFORMS = frozenset(
    {"agent-workspace", "agent-public", "agent-shared"}
)
# Label key present on every agent data volume — the cheap list filter for the
# orphan sweep (catches all three platforms in one call).
_AGENT_VOLUME_LABEL_KEY = "trinity.agent-name"
# #3214: the stack that created the volume — this install's `installation_id`
# (`instance_identity.get_instance_id`). Docker volumes are daemon-global, so a
# second stack on the same daemon must be able to tell its own volumes from
# another stack's; the orphan sweep reclaims only volumes carrying OUR value.
# Labels are immutable after creation, so volumes created before this label
# existed carry none — they are never auto-reclaimed by the sweep.
AGENT_VOLUME_INSTANCE_LABEL = "trinity.instance"


def _resolve_instance_id() -> Optional[str]:
    from services.instance_identity import get_instance_id
    return get_instance_id()


def agent_volume_labels(volume_base: str, platform: str) -> Dict[str, str]:
    """The labels every agent data volume is created with (#3214) — the ONE
    builder, so no creation path can forget the instance label. An unresolvable
    instance id yields an unlabelled volume (never a wrong label): such a
    volume is simply never an orphan-sweep candidate."""
    labels = {"trinity.platform": platform, "trinity.agent-name": volume_base}
    instance_id = _resolve_instance_id()
    if instance_id:
        labels[AGENT_VOLUME_INSTANCE_LABEL] = instance_id
    return labels
# Mount destination of the agent's durable home volume (#1169) — the bind every
# `agent-{base}-workspace` volume is attached at.
AGENT_HOME_PATH = "/home/developer"


def _volume_labels(volume) -> Dict[str, str]:
    try:
        return (volume.attrs.get("Labels") or {}) if volume.attrs else {}
    except Exception:
        return {}


def is_reclaimable_agent_volume(volume, volume_base: str, instance_id: Optional[str] = None) -> bool:
    """Fail-closed guard: True ONLY if ``volume`` is one of ``volume_base``'s
    agent data volumes (name AND label both match; #1581 double-guard).

    Refuses when the name isn't exactly ``agent-{volume_base}-{suffix}``, the
    ``trinity.agent-name`` label is absent or differs, or the
    ``trinity.platform`` label isn't an agent-data platform.

    Scope (#1664): this checks that the volume's identity is INTERNALLY
    CONSISTENT and is the one the caller asked for — it is the last line of
    defence against a mis-targeted removal, NOT evidence that the data is
    dead. It cannot be: after a rename both the name and the (immutable) label
    keep describing an agent that no longer exists, so a live agent's home
    volume passes this guard for its former name. Liveness is the caller's
    burden — `db.is_volume_base_reserved` for ownership plus
    `list_attached_volume_names` for in-use — and `volume_base` must therefore
    come from `db.get_volume_base_name(agent)`, never from f-stringing an
    agent's current name.

    Stack scope (#3214): a volume labelled for ANOTHER instance is never
    reclaimable, and a labelled volume is refused when ``instance_id`` (ours)
    is unknown — two stacks on one daemon can both have an agent named
    ``alpha``, so name + label alone cannot say whose data it is. An
    UNLABELLED (pre-#3214) volume keeps the guard as it was: the retention
    purge reaches it only from this stack's own ownership row, and the orphan
    sweep never lists one.
    """
    if not volume_base:
        return False
    name = getattr(volume, "name", None)
    if name not in {f"agent-{volume_base}-{s}" for s in _AGENT_VOLUME_SUFFIXES}:
        return False
    labels = _volume_labels(volume)
    if labels.get("trinity.agent-name") != volume_base:
        return False
    if labels.get("trinity.platform") not in _AGENT_VOLUME_PLATFORMS:
        return False
    owner = labels.get(AGENT_VOLUME_INSTANCE_LABEL)
    if owner is not None and (not instance_id or owner != instance_id):
        return False
    return True


async def remove_agent_volumes(volume_base: str, instance_id: Optional[str] = None) -> int:
    """Remove the data volumes (workspace/public/shared) under ``volume_base``
    — #1581.

    Called at the retention hard-purge (the instant the agent becomes
    unrecoverable), NEVER at soft-delete. Each candidate is re-checked by
    :func:`is_reclaimable_agent_volume` before removal (name + label). Missing
    volumes are a no-op; an in-use volume is left for the next sweep (the
    container should already be gone at purge time). Returns the count removed.

    ``volume_base`` is a VOLUME base, not necessarily an agent name (#1664):
    a renamed agent's volumes keep the pre-rename base, so callers holding an
    agent name must resolve it via ``db.get_volume_base_name(agent)`` — while
    the ownership row still exists.

    ``instance_id`` is this stack's identity (#3214), resolved here when not
    given; a volume labelled for another stack is refused by the guard.
    Every removal is logged at WARNING as unrecoverable — it destroys the
    agent's data, so no instance of it is routine (#1638).
    """
    if not await _docker_client_present():
        return 0
    if instance_id is None:
        instance_id = _resolve_instance_id()
    removed = 0
    for suffix in _AGENT_VOLUME_SUFFIXES:
        vol_name = f"agent-{volume_base}-{suffix}"
        try:
            volume = await volume_get(vol_name)
        except docker.errors.NotFound:
            continue
        except Exception as e:
            logger.warning(f"[#1581] could not read volume {vol_name}: {e}")
            continue
        if not is_reclaimable_agent_volume(volume, volume_base, instance_id):
            logger.error(
                f"[#1581] refusing to remove volume {vol_name}: guard "
                f"(name+label+instance) did not match base {volume_base}"
            )
            continue
        try:
            await volume_remove(volume, force=True)
            removed += 1
            logger.warning(
                f"[#1581] removed agent volume {vol_name} — its data is "
                f"unrecoverable"
            )
        except docker.errors.NotFound:
            continue
        except docker.errors.APIError as e:
            # 409 = still in use by a container — retry on the next sweep.
            logger.warning(
                f"[#1581] volume {vol_name} in use / not removable yet: {e}"
            )
        except Exception as e:
            logger.warning(f"[#1581] failed to remove volume {vol_name}: {e}")
    return removed


async def list_attached_volume_names() -> Optional[Set[str]]:
    """Names of every named volume mounted by ANY container, running or not
    (#1664). Returns None when the answer can't be established.

    Docker-as-truth liveness signal for the #1581 orphan sweep (Invariant #11):
    a volume someone mounts is somebody's live data regardless of what its own
    name and labels claim — the case a renamed agent creates, since its home
    volume keeps the pre-rename name AND label forever.

    Deliberately unfiltered by label: a volume mounted by a container Trinity
    doesn't recognize is still in use, and the sweep's job is to refuse to
    destroy it. Fail-closed — the None on error means "unknown", and the caller
    must skip the cycle rather than reclaim on a blind guess.
    """
    loop = asyncio.get_event_loop()

    def _collect() -> Optional[Set[str]]:
        docker_client = docker_service.get_docker_client()
        if docker_client is None:
            return None
        names: Set[str] = set()
        # Mounts come back on the list payload itself (/containers/json), so
        # this is one API call — no per-container inspect.
        for container in docker_client.containers.list(all=True):
            for mount in (container.attrs.get("Mounts") or []):
                if mount.get("Type") == "volume" and mount.get("Name"):
                    names.add(mount["Name"])
        return names

    try:
        return await loop.run_in_executor(_docker_executor, _collect)
    except Exception as e:
        logger.error(f"[#1664] listing attached volumes failed: {e}")
        return None


async def get_agent_workspace_volume_map() -> Dict[str, str]:
    """Map each agent container's agent name → the volume it mounts at the
    agent home path (#1664). Best-effort: returns {} on error.

    The container *name* is authoritative for the agent's current name (rename
    renames the container, and `list_all_agents_fast` reads it the same way);
    the mount is authoritative for which volume that agent actually uses. The
    pair is the only surviving record of a rename that happened before
    `agent_ownership.volume_base_name` existed, which is what the boot-time
    heal reconstructs it from.
    """
    loop = asyncio.get_event_loop()

    def _collect() -> Dict[str, str]:
        docker_client = docker_service.get_docker_client()
        if docker_client is None:
            return {}
        mapping: Dict[str, str] = {}
        for container in docker_client.containers.list(
            all=True, filters={"label": "trinity.platform=agent"}
        ):
            agent_name = container.name.removeprefix("agent-")
            if not agent_name:
                continue
            for mount in (container.attrs.get("Mounts") or []):
                if (
                    mount.get("Type") == "volume"
                    and mount.get("Destination") == AGENT_HOME_PATH
                    and mount.get("Name")
                ):
                    mapping[agent_name] = mount["Name"]
                    break
        return mapping

    try:
        return await loop.run_in_executor(_docker_executor, _collect)
    except Exception as e:
        logger.error(f"[#1664] reading agent workspace mounts failed: {e}")
        return {}


def volume_base_from_workspace_volume(volume_name: str) -> Optional[str]:
    """``agent-foo-workspace`` → ``foo``; None for anything else (#1664)."""
    if not volume_name or not volume_name.startswith("agent-"):
        return None
    if not volume_name.endswith("-workspace"):
        return None
    base = volume_name[len("agent-"):-len("-workspace")]
    return base or None


async def list_agent_data_volumes(instance_id: str) -> List[Any]:
    """THIS stack's agent data volumes (any agent) — the #1581 orphan sweep's
    candidates.

    Filtered at the daemon on the agent label key AND the instance label's
    key+value (#3214): Docker volumes are daemon-global, and a volume another
    stack created must never be a candidate here, whatever its ownership looks
    like from this stack's database. Returns raw volume objects — callers read
    ``.name`` / ``.attrs`` (``Labels['trinity.agent-name']``, ``CreatedAt``).
    """
    if not instance_id or not await _docker_client_present():
        return []
    return await _list_volumes(
        [_AGENT_VOLUME_LABEL_KEY, f"{AGENT_VOLUME_INSTANCE_LABEL}={instance_id}"]
    )


async def list_all_agent_data_volumes() -> List[Any]:
    """Every agent data volume on the daemon, by label key — ANY stack's.

    Never a removal candidate list (#3214): the orphan sweep reads it only to
    NAME legacy unlabelled volumes for a human. Reclaiming from it is the bug
    #3214 fixed.
    """
    if not await _docker_client_present():
        return []
    return await _list_volumes([_AGENT_VOLUME_LABEL_KEY])


async def _docker_client_present() -> bool:
    """True when a Docker client is available. Acquisition (which may attempt a
    reconnect, #4406) runs in the executor, never on the event loop."""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(
        _docker_executor, lambda: docker_service.get_docker_client() is not None
    )


async def _list_volumes(label_filters: List[str]) -> List[Any]:
    loop = asyncio.get_event_loop()
    try:
        return await loop.run_in_executor(
            _docker_executor,
            lambda: docker_service.get_docker_client().volumes.list(filters={"label": label_filters}),
        )
    except Exception as e:
        logger.error(f"[#1581] listing agent data volumes failed: {e}")
        return []


# =============================================================================
# Container Creation (Complex)
# =============================================================================

async def containers_run(
    image: str,
    command: Optional[str] = None,
    **kwargs
) -> Any:
    """
    Run a container without blocking the event loop.

    Accepts all docker-py containers.run() kwargs.

    Args:
        image: Image name
        command: Optional command to run
        **kwargs: All other containers.run() parameters

    Returns:
        Container object (if detach=True) or logs
    """
    loop = asyncio.get_event_loop()

    def _run():
        docker_client = docker_service.get_docker_client()
        _cap_nano_cpus_to_host(kwargs)
        return docker_client.containers.run(image, command=command, **kwargs)

    return await loop.run_in_executor(_docker_executor, _run)


def _cap_nano_cpus_to_host(kwargs: Dict[str, Any]) -> None:
    """#2318: Docker rejects NanoCpus above the host's CPU count with a 400, so a
    template asking for more CPUs than the host has (trinity-system asks for 4)
    could never be created on a smaller host. Cap the limit here, the one seam
    every agent create/recreate goes through. The `trinity.cpu` label keeps the
    requested value: the resource drift check compares it with the DB setting,
    and a capped label would recreate the agent on every start."""
    requested = kwargs.get("nano_cpus")
    if not requested:
        return
    try:
        host_nano = int(docker_service.get_docker_client().info()["NCPU"]) * 1_000_000_000
    except Exception as e:  # noqa: BLE001 — unknown host size: let Docker decide
        logger.warning(f"[#2318] could not read host CPU count, CPU limit not capped: {e}")
        return
    if requested > host_nano:
        logger.warning(
            f"[#2318] CPU limit {requested / 1e9:g} exceeds the host's "
            f"{host_nano / 1e9:g} CPUs; capping to {host_nano / 1e9:g}"
        )
        kwargs["nano_cpus"] = host_nano


# =============================================================================
# Container Exec Operations
# =============================================================================

async def container_exec_run(
    container,
    cmd: str,
    user: str = None,
    workdir: str = None,
    environment: Dict[str, str] = None
) -> Any:
    """Execute a command in a container without blocking the event loop.

    Args:
        container: Docker container object
        cmd: Command to execute
        user: Optional user to run as
        workdir: Optional working directory
        environment: Optional environment variables

    Returns:
        ExecResult with exit_code and output
    """
    loop = asyncio.get_event_loop()

    def _exec():
        kwargs = {}
        if user:
            kwargs['user'] = user
        if workdir:
            kwargs['workdir'] = workdir
        if environment:
            kwargs['environment'] = environment
        return container.exec_run(cmd, **kwargs)

    return await loop.run_in_executor(_docker_executor, _exec)


async def container_get_archive(container, path: str) -> tuple:
    """Read a tar archive out of a container without blocking the event loop.

    Args:
        container: Docker container object
        path: Source path inside the container

    Returns:
        (stream_generator, stat_dict) matching docker-py's return shape.
        Raises docker.errors.NotFound when the path doesn't exist.
    """
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(
        _docker_executor,
        lambda: container.get_archive(path),
    )


async def container_put_archive(container, path: str, data: bytes) -> bool:
    """Write a tar archive into a container without blocking the event loop.

    Args:
        container: Docker container object
        path: Destination directory inside the container
        data: tar archive bytes (use tarfile to create)

    Returns:
        True on success, False on failure.
    """
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(
        _docker_executor,
        lambda: container.put_archive(path, data)
    )


async def api_exec_create(
    container_id: str,
    cmd: list,
    stdin: bool = True,
    tty: bool = True,
    stdout: bool = True,
    stderr: bool = True,
    user: str = None,
    workdir: str = None,
    environment: Dict[str, str] = None
) -> Dict[str, Any]:
    """Create an exec instance using Docker API without blocking.

    Args:
        container_id: Container ID
        cmd: Command as list of strings
        stdin: Attach stdin
        tty: Allocate TTY
        stdout: Attach stdout
        stderr: Attach stderr
        user: Optional user
        workdir: Optional working directory
        environment: Optional environment dict

    Returns:
        Exec instance dict with 'Id' key
    """
    loop = asyncio.get_event_loop()

    def _create():
        docker_client = docker_service.get_docker_client()
        return docker_client.api.exec_create(
            container_id,
            cmd,
            stdin=stdin,
            tty=tty,
            stdout=stdout,
            stderr=stderr,
            user=user,
            workdir=workdir,
            environment=environment
        )

    return await loop.run_in_executor(_docker_executor, _create)


async def api_exec_start(exec_id: str, socket: bool = False, tty: bool = True) -> Any:
    """Start an exec instance using Docker API without blocking.

    Args:
        exec_id: Exec instance ID
        socket: Return socket for bidirectional communication
        tty: Use TTY mode

    Returns:
        Socket object (if socket=True) or output
    """
    loop = asyncio.get_event_loop()

    def _start():
        docker_client = docker_service.get_docker_client()
        return docker_client.api.exec_start(exec_id, socket=socket, tty=tty)

    return await loop.run_in_executor(_docker_executor, _start)


# =============================================================================
# Container Listing (Already optimized in docker_service.py)
# =============================================================================
# Note: list_all_agents() and list_all_agents_fast() are already efficient
# and don't require async wrappers as they complete quickly (<50ms).
# Only wrap if profiling shows they become a bottleneck.
