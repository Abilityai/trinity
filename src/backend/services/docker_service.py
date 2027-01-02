"""
Docker service for managing agent containers.
"""
import logging
import threading
import time
from typing import Dict, List, Optional, Set, Union
import docker
from models import AgentStatus
from redis_breaker_util import get_breaker_redis
from utils.helpers import parse_iso_timestamp, utc_now
from services.agent_runtime_record import RUNTIME_ASSUMED_LABEL  # #5118

logger = logging.getLogger(__name__)

# #1131: throttle the "socket access denied" WARN. The denial is a persistent
# condition (a wrong group_add GID stays wrong until the operator fixes .env),
# and list_all_agents_fast() is hit by the 5s heartbeat-watch and operator-queue
# loops, the 30s monitoring loop, and many request handlers — so an unthrottled
# warn floods Vector (~24+/min indefinitely). Log at most once per window so the
# failure stays observable without drowning the log stream. Module-level state;
# the GIL makes the read-modify-write atomic enough that a rare duplicate warn
# under a race is harmless.
_SOCKET_WARN_THROTTLE_S = 60.0
_last_socket_warn_monotonic: Optional[float] = None

# #2196: the tri-state readers below get their OWN throttle slots. Sharing
# `_last_socket_warn_monotonic` would let whichever function warned first
# silence the others for a full window — so a persistent fault on the roster
# path could go unlogged because an unrelated poll had just reported it.
_last_warn_monotonic: Dict[str, float] = {}


def _warn_throttled(slot: str, message: str, *args, level: int = logging.WARNING) -> None:
    """WARN at most once per `_SOCKET_WARN_THROTTLE_S` per `slot` (#2196).

    Same rationale as `list_all_agents_fast`'s throttle: a denied socket is a
    persistent condition on a per-request path, so an unthrottled warn floods
    Vector — but the failure must stay diagnosable, and a silent Docker fault is
    exactly what makes the tri-state distinction unverifiable in production.
    """
    now = time.monotonic()
    last = _last_warn_monotonic.get(slot)
    if last is None or now - last >= _SOCKET_WARN_THROTTLE_S:
        _last_warn_monotonic[slot] = now
        logger.log(level, message, *args)


# Initialize Docker client
try:
    docker_client = docker.from_env()
except Exception as e:
    print(f"Warning: Could not connect to Docker: {e}")
    docker_client = None

# #4406: a backend that boots before the Docker socket is reachable used to keep
# `docker_client = None` until restart, so the roster stayed empty. The readers in
# this module, and every caller outside it, go through get_docker_client(), which
# retries with backoff. Never `from services.docker_service import docker_client`:
# that binds the value from import time and never sees a reconnect.
_DOCKER_RETRY_INITIAL_S = 1.0
_DOCKER_RETRY_MAX_S = 60.0
_docker_retry_delay_s = _DOCKER_RETRY_INITIAL_S
_next_docker_attempt_monotonic: Optional[float] = None
_docker_connect_lock = threading.Lock()


def get_docker_client():
    """The Docker client, or None while Docker is unreachable.

    When there is no client, this starts one connect attempt on a background
    thread and returns None right away, so no caller (sync or on the event loop)
    ever waits on `docker.from_env()`, which can block for a TCP timeout. The
    attempt stores the client for the next call. Attempts are spaced from
    `_DOCKER_RETRY_INITIAL_S`, doubling up to `_DOCKER_RETRY_MAX_S`, so the 5s
    poll loops do not hammer a dead socket, and only one runs at a time.
    """
    if docker_client is not None:
        return docker_client
    if not _docker_connect_lock.acquire(blocking=False):
        return None  # an attempt is already running
    if docker_client is not None or (
        _next_docker_attempt_monotonic is not None
        and time.monotonic() < _next_docker_attempt_monotonic
    ):
        _docker_connect_lock.release()
        return docker_client
    try:
        _start_docker_connect()
    except Exception as e:
        # A thread that cannot start is a failed attempt: no client yet, the next
        # attempt waits out the delay, and the caller gets None like any other
        # reader instead of an exception.
        _schedule_next_docker_attempt()
        _docker_connect_lock.release()
        _warn_throttled("docker_connect", "Could not start a Docker connect attempt: %s", e)
        return None
    except BaseException:
        _docker_connect_lock.release()
        raise
    return None


def _schedule_next_docker_attempt() -> None:
    """After a failed attempt: the next one waits the current delay, which doubles."""
    global _docker_retry_delay_s, _next_docker_attempt_monotonic
    _next_docker_attempt_monotonic = time.monotonic() + _docker_retry_delay_s
    _docker_retry_delay_s = min(_docker_retry_delay_s * 2, _DOCKER_RETRY_MAX_S)


def _start_docker_connect() -> None:
    threading.Thread(
        target=_attempt_docker_connect, name="docker-reconnect", daemon=True
    ).start()


def _attempt_docker_connect() -> None:
    """One connect attempt. The caller holds `_docker_connect_lock`; this releases it."""
    global docker_client, _docker_retry_delay_s, _next_docker_attempt_monotonic
    try:
        try:
            client = docker.from_env()
        except Exception as e:
            # From when the attempt failed, so a slow failure still waits out the delay.
            _schedule_next_docker_attempt()
            # INFO: an install that runs without Docker on purpose (demo mode) logs
            # this once a minute while something polls the roster (#4406 review).
            _warn_throttled("docker_connect", "Docker still unreachable: %s", e, level=logging.INFO)
            return
        docker_client = client
        _docker_retry_delay_s = _DOCKER_RETRY_INITIAL_S
        _next_docker_attempt_monotonic = None
        logger.info("Connected to Docker after it was unreachable")
    finally:
        _docker_connect_lock.release()


def get_agent_container(name: str):
    """Get agent container directly from Docker by name."""
    client = get_docker_client()
    if not client:
        return None
    try:
        container = client.containers.get(f"agent-{name}")
        return container
    except docker.errors.NotFound:
        return None
    except Exception:
        return None


def get_agent_runtime(name: str) -> str:
    """Best-effort resolve an agent's execution runtime from its Docker label.

    Reads the ``trinity.agent-runtime`` label (written at create time by
    ``crud.py``). Used to make the platform system prompt runtime-aware (#1187
    F-MCP). Never raises and never blocks dispatch — any failure (no Docker
    client, container gone, missing label) falls back to ``"claude-code"``, which
    preserves the historical Claude/Gemini prompt naming.
    """
    container = get_agent_container(name)
    if container is None:
        return "claude-code"
    try:
        return container.labels.get("trinity.agent-runtime", "claude-code") or "claude-code"
    except Exception:
        return "claude-code"


def read_agent_runtime(name: str) -> Optional[str]:
    """The strict form of `get_agent_runtime`: None when the container or its
    labels cannot be read, so a caller that states a fact about the runtime does
    not state it about an agent it could not see (trinity-enterprise#1621). A
    container with no label is Claude Code, as an unset AGENT_RUNTIME is."""
    container = get_agent_container(name)
    if container is None:
        return None
    try:
        value = container.labels.get("trinity.agent-runtime") or "claude-code"
    except Exception:  # noqa: BLE001 - unreadable
        return None
    return value if isinstance(value, str) else None


def get_agent_claude_code_version(name: str) -> Optional[str]:
    """The Claude Code version the agent's base image was built with, or None
    (#4757). Read from the ``trinity.claude-code-version`` image label, which
    Docker merges into the container's labels; an image built before the label
    existed carries none. Never raises — None means "not proven"."""
    container = get_agent_container(name)
    if container is None:
        return None
    try:
        return container.labels.get("trinity.claude-code-version") or None
    except Exception:
        return None


def read_runtime_model(name: str, *, strict: bool = False) -> Optional[str]:
    """The container's ``AGENT_RUNTIME_MODEL`` (its template's ``runtime.model``),
    or None (#4442). Running or stopped; blocking, so call it off the loop.

    Only that one key is taken. The env also holds credentials, so neither the
    env nor ``attrs`` is returned or logged, and a failure logs its type only
    (a traceback can carry ``attrs``). ``strict`` raises when there was nothing
    to read, for a caller that must tell "none set" from "unknown".
    """
    try:
        container = get_agent_container(name)
        if container is None:
            if strict:
                raise LookupError("no container")
            return None
        env = ((container.attrs or {}).get("Config") or {}).get("Env") or []
    except Exception as e:  # noqa: BLE001 — no exc_info, see above
        logger.warning("could not read %s's runtime model: %s", name, type(e).__name__)
        if strict:
            raise RuntimeError("runtime model unreadable") from None
        return None
    for item in env:
        if isinstance(item, str) and item.startswith("AGENT_RUNTIME_MODEL="):
            return item.partition("=")[2].strip() or None
    return None


def kind_from_labels(labels) -> Optional[str]:
    """trinity-enterprise#1007: the create-time kind from `trinity.kind`.

    None means unknown — an agent created before the label existed, a container
    rebuilt by `recreate_missing_container`, the system agent — and is never
    defaulted to a kind; an unrecognised value reads as None too."""
    value = (labels or {}).get("trinity.kind")
    return value if value in ("agent", "deployment") else None


def get_agent_status_from_container(container) -> AgentStatus:
    """Convert a Docker container to AgentStatus using container labels."""
    labels = container.labels
    # Use container name as authoritative source (handles rename correctly)
    # Container name is "agent-{name}", so strip the prefix
    agent_name = container.name.removeprefix("agent-")

    # Normalize Docker status to simpler values for frontend
    # Docker statuses: created, running, paused, restarting, removing, exited, dead
    #
    # #2541: `restarting` counts as stopped. It became reachable for every agent
    # when containers started being born `unless-stopped` — most visibly as the
    # transient state during a host-reboot recovery, i.e. exactly when someone is
    # watching. Passed through verbatim it matches neither of the frontend's
    # exact-equality filters (stores/agents.js `runningAgents`/`stoppedAgents`),
    # so the agent shows in NEITHER list; and `agent_container_states` below has
    # always called such a container "stopped". All three mappings now agree.
    docker_status = container.status
    if docker_status in ("exited", "dead", "created", "restarting"):
        normalized_status = "stopped"
    elif docker_status == "running":
        normalized_status = "running"
    else:
        normalized_status = docker_status  # paused, removing, etc.

    # Extract runtime from container environment variables
    runtime = "claude-code"  # Default
    try:
        # Get environment variables from container attrs
        env_list = container.attrs.get("Config", {}).get("Env", [])
        for env in env_list:
            if env.startswith("AGENT_RUNTIME="):
                runtime = env.split("=", 1)[1]
                break
    except Exception:
        pass  # Use default if we can't read env vars

    # Extract base image version from container labels or image labels
    base_image_version = labels.get("trinity.base-image-version")
    if not base_image_version:
        # Try to get from image labels
        try:
            image = container.image
            image_labels = image.labels or {}
            base_image_version = image_labels.get("trinity.base-image-version")
        except Exception:
            pass

    return AgentStatus(
        name=agent_name,
        status=normalized_status,
        port=int(labels.get("trinity.ssh-port", "0")),
        created=parse_iso_timestamp(labels["trinity.created"]) if labels.get("trinity.created") else utc_now(),
        resources={
            "cpu": labels.get("trinity.cpu", "2"),
            "memory": labels.get("trinity.memory", "4g")
        },
        container_id=container.id,
        template=labels.get("trinity.template", None) or None,
        runtime=runtime,
        base_image_version=base_image_version,
        ephemeral=labels.get("trinity.ephemeral") == "true",  # trinity-enterprise#69
        kind=kind_from_labels(labels),  # trinity-enterprise#1007
        runtime_assumed=labels.get(RUNTIME_ASSUMED_LABEL) == "true",  # #5118
    )


def list_all_agents() -> List[AgentStatus]:
    """List all Trinity agent containers from Docker."""
    client = get_docker_client()
    if not client:
        return []
    try:
        containers = client.containers.list(
            all=True,
            filters={"label": "trinity.platform=agent"}
        )
        return [get_agent_status_from_container(c) for c in containers]
    except Exception as e:
        print(f"Error listing agents from Docker: {e}")
        return []


def list_ephemeral_agent_containers() -> list:
    """Containers labeled ``trinity.ephemeral=true``, any state
    (trinity-enterprise#69).

    Used by the cleanup GC's Docker-as-truth orphan pass: an ephemeral
    container whose ownership row is gone (backend restarted mid-create or
    mid-discard) is reclaimable from the label alone. Returns raw container
    objects — callers read ``.labels`` (``trinity.agent-name``,
    ``trinity.created``) for the grace-window check.
    """
    client = get_docker_client()
    if not client:
        return []
    try:
        return client.containers.list(
            all=True,
            filters={"label": "trinity.ephemeral=true"},
        )
    except Exception as e:
        logger.error(f"Error listing ephemeral agent containers: {e}")
        return []


def list_all_agents_fast() -> List[AgentStatus]:
    """
    List all Trinity agent containers WITHOUT expensive Docker operations.

    This function extracts data ONLY from container labels and basic status,
    avoiding potentially slow operations like:
    - container.attrs (full inspect API call)
    - container.image (image metadata lookup)
    - container.stats() (CPU sampling - 2+ seconds per container)

    Use this for agent list endpoints where you need quick response times.
    Use list_all_agents() when you need full agent metadata.

    Performance: ~50ms for 10 agents vs ~2-3s with full metadata.
    """
    client = get_docker_client()
    if not client:
        return []
    try:
        containers = client.containers.list(
            all=True,
            filters={"label": "trinity.platform=agent"}
        )

        agents = []
        for container in containers:
            labels = container.labels
            # Use container name as authoritative source (handles rename correctly)
            agent_name = container.name.removeprefix("agent-")

            # Normalize Docker status to simpler values for frontend.
            # Kept byte-equivalent to `get_agent_status_from_container` above —
            # including `restarting` (#2541). The two are copy-pasted twins, so
            # a fix applied to one only is a fix that reaches one API surface.
            docker_status = container.status
            if docker_status in ("exited", "dead", "created", "restarting"):
                normalized_status = "stopped"
            elif docker_status == "running":
                normalized_status = "running"
            else:
                normalized_status = docker_status

            # Extract only data available in labels - no container.attrs or container.image
            agent = AgentStatus(
                name=agent_name,
                status=normalized_status,
                port=int(labels.get("trinity.ssh-port", "0")),
                created=parse_iso_timestamp(labels["trinity.created"]) if labels.get("trinity.created") else utc_now(),
                resources={
                    "cpu": labels.get("trinity.cpu", "2"),
                    "memory": labels.get("trinity.memory", "4g")
                },
                container_id=container.id,
                template=labels.get("trinity.template", None) or None,
                # Label written at create time is `trinity.agent-runtime` (crud.py);
                # `trinity.runtime` is never written, so reading it always reported
                # claude-code and broke the RuntimeBadge for Codex/Gemini agents
                # in every fast-path view (#1187 review I6).
                runtime=labels.get("trinity.agent-runtime", "claude-code"),
                base_image_version=labels.get("trinity.base-image-version"),  # Label only, no image lookup
                ephemeral=labels.get("trinity.ephemeral") == "true",  # trinity-enterprise#69
                kind=kind_from_labels(labels),  # trinity-enterprise#1007
                runtime_assumed=labels.get(RUNTIME_ASSUMED_LABEL) == "true",  # #5118
            )
            agents.append(agent)

        return agents
    except Exception as e:
        # #1131: a denied docker.sock (e.g. wrong group_add GID on macOS Docker
        # Desktop) raises here; swallowing it silently showed "No agents" in the
        # UI with nothing in the logs. WARN so the failure is diagnosable — but
        # throttled (see _SOCKET_WARN_THROTTLE_S) so a persistent denial on this
        # per-poll hot path doesn't flood the logs. The broad catch can also see
        # transient daemon restarts / timeouts (which likewise repeat on this hot
        # path, so the throttle stays universal); the message stays generic rather
        # than asserting "socket access denied", and carries the exception text —
        # enough to identify the cause without exc_info.
        global _last_socket_warn_monotonic
        now = time.monotonic()
        if (
            _last_socket_warn_monotonic is None
            or now - _last_socket_warn_monotonic >= _SOCKET_WARN_THROTTLE_S
        ):
            _last_socket_warn_monotonic = now
            logger.warning("Failed to list agents from Docker: %s", e)
        return []


# #2196: the tri-state container-state readers.
#
# NO pre-existing helper in this module can distinguish "Docker says this agent
# has no container" from "Docker could not be asked": `get_agent_container`
# returns None for both, and `list_all_agents_fast` returns [] for both. That one
# missing distinction is why a naive "hide agents with no container" reconcile is
# dangerous — a daemon restart or a wrong `group_add` GID would report the whole
# fleet as absent, which on the client-facing Workspace roster means telling a
# paying customer they have no agents.
#
# So these two return `None` for *unreadable* and a real answer otherwise, and
# every consumer is expected to treat `None` as "render as if nothing changed".
# `list_all_agents_fast`'s []-on-fault contract is deliberately NOT changed —
# ~60 stub sites and many callers depend on it.


def agent_container_states() -> Optional[Dict[str, str]]:
    """Every Trinity agent container's coarse state, in ONE Docker round trip.

    Returns ``{agent_name: "running" | "stopped"}``, or ``None`` when Docker
    could not be asked. ``{}`` is a real answer ("Docker looked; there are no
    agent containers") and is deliberately distinct from ``None``.

    ``sparse=True`` is load-bearing, and it constrains the body:

    * Without it, docker-py's ``ContainerCollection.list`` runs a FULL INSPECT
      per container (``containers.append(self.get(r['Id']))``), so this would
      cost ``1 list + N_fleet inspects`` — worse than the N_roster inspects it
      replaces for the typical 1-3-agent Workspace client on a large fleet.
      With it, the cost is one HTTP call regardless of fleet size.
    * Under sparse, ``container.name`` returns **None** (the summary carries
      ``Names``, a list, not ``Name``) and ``container.labels`` **raises**
      ``DockerException``. Both fail in the *safe* direction — every caller
      would read "unknown" forever with a green test suite — so the key is taken
      from ``attrs["Names"][0]`` and the label is never read here.
      ``container.status`` is safe: its property handles both shapes.

    Keyed by container NAME, never by the ``trinity.agent-name`` label: rename
    moves the container name (``docker_utils.container_rename``) while the label
    is written once at create and goes stale, so label-keying would report every
    renamed agent as having no container. Same reason
    ``list_all_agents_fast`` says "use container name as authoritative source".

    The status is classified EXPLICITLY. ``list_all_agents_fast`` falls through
    with ``else: normalized_status = docker_status``, which passes ``paused``
    and — routinely, during any delete — ``removing`` straight to the caller;
    consumers of this function map the result onto a closed set, so a raw status
    escaping here would fail their validation instead of degrading. (``restarting``
    was in that list until #2541 folded it into the stopped tuple on both
    normalizers, so all three mappings now agree on it — see RESTART-005.)
    """
    client = get_docker_client()
    if not client:
        return None
    try:
        containers = client.containers.list(
            all=True,
            filters={"label": "trinity.platform=agent"},   # server-side; unaffected by sparse
            sparse=True,
        )
        states: Dict[str, str] = {}
        for container in containers:
            raw = (container.attrs.get("Names") or [""])[0] or ""
            name = raw.lstrip("/").removeprefix("agent-")
            if not name:
                continue
            states[name] = "running" if container.status == "running" else "stopped"
        return states
    except Exception as e:  # noqa: BLE001 — unreadable Docker is a valid answer here
        # Total by design: anything unexpected (no daemon, denied socket, a shape
        # this code does not understand) resolves to "could not be asked", which
        # every consumer renders as today's behaviour. A partial map would be
        # worse — a skipped entry reads as "that agent has no container".
        _warn_throttled(
            "agent_container_states",
            "Failed to read agent container states from Docker: %s", e,
        )
        return None


def agent_container_runtimes() -> Optional[Dict[str, str]]:
    """Every Trinity agent container's execution RUNTIME, in ONE Docker round trip.

    Returns ``{agent_name: "claude-code" | "codex" | "gemini" | …}``, or ``None``
    when Docker could not be asked. Same tri-state discipline, same keying and
    the same ``sparse=True`` cost bound as :func:`agent_container_states` — this
    is the batch form of :func:`get_agent_runtime`, added for the Workspace
    roster (ent#403), which needs the runtime for EVERY rostered agent and must
    not pay ``get_agent_runtime``'s inspect-per-agent (the #2160 cost).

    The sparse constraint is the same trap with a different exit. Under
    ``sparse=True`` docker-py's ``container.labels`` **raises** — it reads
    ``attrs["Config"]["Labels"]``, which only a full inspect populates — so the
    label is taken from ``attrs["Labels"]``, the key the ``/containers/json``
    SUMMARY actually carries. Reading ``.labels`` here would raise on every
    container, be swallowed by the ``except`` below, and return ``None``
    forever: safe, silent, and permanently wrong.

    Fails OPEN at the call site, not here: a name absent from a valid map, or an
    unreadable Docker, leaves the caller with no runtime, and ent#403 resolves
    that to ``"claude-code"`` — the same fallback ``get_agent_runtime``
    documents. Denying a working affordance on every Claude agent because one
    Docker read hiccuped is the #2196 inversion.
    """
    client = get_docker_client()
    if not client:
        return None
    try:
        containers = client.containers.list(
            all=True,
            filters={"label": "trinity.platform=agent"},   # server-side; unaffected by sparse
            sparse=True,
        )
        runtimes: Dict[str, str] = {}
        for container in containers:
            raw = (container.attrs.get("Names") or [""])[0] or ""
            name = raw.lstrip("/").removeprefix("agent-")
            if not name:
                continue
            labels = container.attrs.get("Labels") or {}
            if not isinstance(labels, dict):
                labels = {}
            runtimes[name] = labels.get("trinity.agent-runtime") or "claude-code"
        return runtimes
    except Exception as e:  # noqa: BLE001 — unreadable Docker is a valid answer here
        _warn_throttled(
            "agent_container_runtimes",
            "Failed to read agent container runtimes from Docker: %s", e,
        )
        return None


def agent_container_runtime_labels() -> Optional[Dict[str, Optional[str]]]:
    """Every Trinity agent container's RAW ``trinity.agent-runtime`` label, in
    ONE Docker round trip (#2572).

    Returns ``{agent_name: label_or_None}``, or ``None`` when Docker could not
    be asked — the same tri-state, keying and ``sparse=True`` cost bound as
    :func:`agent_container_runtimes`, and the same trap: under ``sparse`` the
    label must come from ``attrs["Labels"]`` because docker-py's
    ``container.labels`` reads ``attrs["Config"]["Labels"]`` and **raises**.

    The ONE difference from :func:`agent_container_runtimes` is the whole
    reason this exists: that function resolves a missing label to
    ``"claude-code"``, which is right for a UI affordance and **wrong** for
    deciding whether to hand an agent a Claude subscription. ``trinity-system``
    carries no ``trinity.agent-runtime`` label at all (see
    ``system_agent_service._create_system_agent``'s label set), so a consumer
    that must be label-STRICT — "adopt only on positive evidence of a Claude
    runtime" (#1187 decision 7) — needs the raw value with absence preserved.
    A name absent from the mapping means *this agent has no container*, which
    is again distinct from both.
    """
    client = get_docker_client()
    if not client:
        return None
    try:
        containers = client.containers.list(
            all=True,
            filters={"label": "trinity.platform=agent"},   # server-side; unaffected by sparse
            sparse=True,
        )
        labels_by_agent: Dict[str, Optional[str]] = {}
        for container in containers:
            raw = (container.attrs.get("Names") or [""])[0] or ""
            name = raw.lstrip("/").removeprefix("agent-")
            if not name:
                continue
            labels = container.attrs.get("Labels") or {}
            if not isinstance(labels, dict):
                labels = {}
            labels_by_agent[name] = labels.get("trinity.agent-runtime")
        return labels_by_agent
    except Exception as e:  # noqa: BLE001 — unreadable Docker is a valid answer here
        _warn_throttled(
            "agent_container_runtime_labels",
            "Failed to read agent container runtime labels from Docker: %s", e,
        )
        return None


def agent_container_state(name: str) -> Optional[str]:
    """One agent's coarse state: ``"running"``/``"stopped"``/``"missing"``, or
    ``None`` when Docker could not be asked.

    The single-agent form exists so opening ONE agent's page (or taking one
    turn) does not pay a fleet-scale read — the property #2160 exists to
    protect. ``containers.get()`` is not sparse, so ``.labels`` is readable
    here, and the ``trinity.platform`` check is what makes the two forms answer
    the SAME question: the batch call filters on that label server-side, so
    without this check a container merely *named* ``agent-x`` would read as
    absent on the roster and present on the page.
    """
    client = get_docker_client()
    if not client:
        return None
    try:
        container = client.containers.get(f"agent-{name}")
    except docker.errors.NotFound:
        # The distinction `get_agent_container` cannot make: Docker answered,
        # and the answer is "there is no such container".
        return "missing"
    except Exception as e:  # noqa: BLE001
        _warn_throttled(
            "agent_container_state",
            "Failed to read container state for agent %s from Docker: %s", name, e,
        )
        return None
    try:
        if (container.labels or {}).get("trinity.platform") != "agent":
            return "missing"
        return "running" if container.status == "running" else "stopped"
    except Exception as e:  # noqa: BLE001
        _warn_throttled(
            "agent_container_state",
            "Failed to classify container state for agent %s: %s", name, e,
        )
        return None


def get_agent_by_name(name: str) -> Optional[AgentStatus]:
    """Get a specific agent by name from Docker."""
    container = get_agent_container(name)
    if container:
        return get_agent_status_from_container(container)
    return None


def is_port_available(port: int) -> bool:
    """Check if a port is available on the host system.

    #2215 NB: this binds inside the BACKEND CONTAINER'S OWN network namespace.
    Agent SSH ports are host-published by Docker, so another agent's bind is
    invisible from here in production — this is a weak extra filter (it still
    catches backend-container-local binds), never the collision guard. The
    real guards are the label scan + the Redis reservation in
    `get_next_available_port`, plus the bind-conflict retry in crud (D2).
    """
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(1)
            s.bind(('0.0.0.0', port))
            return True
    except (socket.error, OSError):
        return False


# ---------------------------------------------------------------------------
# SSH-port allocation (#2215)
# ---------------------------------------------------------------------------

# Transient per-port reservation bridging the allocator's check and the
# caller's `containers.run`. Once the container exists, its `trinity.ssh-port`
# label is the durable truth (Invariant #11) — the reservation is never a port
# registry, so there is NO release path and NO refresh: TTL-only self-heal.
# crud allocates immediately before the container run (inside its rollback
# fence, after config staging / MCP-key mint / env build / the ent#15 snapshot
# prepopulate / volume builds), so the reserved window is essentially the
# `containers.run` itself plus the bounded bind-conflict retries; the other
# callers (`recreate_missing_container`, the system-agent bootstrap) run within
# a few statements of allocating. 600s is many-x headroom even over the
# observed 60s Docker read timeout; an expired reservation degrades to today's
# behaviour PLUS the crud bind-conflict retry (#2215 D2), and an orphaned
# reservation after a failed create idles one port of ~279 for 10 min.
# Keyspace note (#1560): `port_alloc:{port}` is deliberately NOT `agent:*` —
# the agent_runtime_state registry governs agent-NAME-keyed state cleared
# across the agent lifecycle; this key is port-keyed and self-expiring, and no
# lifecycle event should clear it (clearing a reservation on an agent event
# would un-reserve a port mid-create). Precedent: `ephemeral:quota:{owner_id}`.
_PORT_RESERVATION_TTL_SECONDS = 600
_PORT_RESERVATION_KEY_PREFIX = "port_alloc:"


def _existing_agent_ports_strict() -> Set[int]:
    """Agent SSH ports from container labels — RAISING on a Docker fault.

    Deliberately not `list_all_agents_fast()`: its #1131 swallow degrades a
    listing fault to `[]`, which here would make the allocator compute
    `start_port = 2222` and confidently reserve an existing agent's port —
    `is_port_available` is netns-blind in production, so nothing would catch
    it, and the bounded bind-retry (D2) can't outrun a whole fleet. A failed
    allocation is strictly better than a guaranteed collision, and every
    caller is about to talk to Docker anyway. `docker_client is None` (demo
    mode) still returns the empty set — crud's own 503 fires later, preserving
    demo behaviour. A malformed per-container label skips that container only.
    """
    client = get_docker_client()
    if not client:
        return set()
    try:
        containers = client.containers.list(
            all=True,
            filters={"label": "trinity.platform=agent"},
        )
    except Exception as e:
        raise RuntimeError(
            f"cannot allocate a port: Docker listing failed ({e})"
        ) from e
    ports: Set[int] = set()
    for container in containers:
        try:
            port = int(container.labels.get("trinity.ssh-port", "0"))
        except Exception:
            continue
        if port:
            ports.add(port)
    return ports


def _try_reserve_port(client, port: int) -> bool:
    """`SET port_alloc:{port} "1" NX EX 600` — True reserved, False contended.

    Redis exceptions PROPAGATE; the caller decides fail-open. A dropped `ex`
    would make a stale key permanently unallocatable (no reaper exists), so
    the TTL rides on every reservation.
    """
    return bool(
        client.set(
            f"{_PORT_RESERVATION_KEY_PREFIX}{port}",
            "1",
            nx=True,
            ex=_PORT_RESERVATION_TTL_SECONDS,
        )
    )


def reserve_port_for_recreate(port: int) -> None:
    """Re-assert the reservation for a port a recreate is about to reuse (#2215).

    `recreate_container_with_updated_config` keeps the labeled port across its
    remove->create gap, during which the port is invisible to the allocator —
    and the most-recreated agent tends to hold the fleet's MAX port, exactly
    what a concurrent allocation computes as max+1. SET **without NX** (it is
    that agent's own port; a stale reservation must never block the recreate),
    same TTL. Fail-open, never raises — the reservation is a belt, not a gate.
    """
    try:
        client = get_breaker_redis()
        if client is None:
            return
        client.set(
            f"{_PORT_RESERVATION_KEY_PREFIX}{port}",
            "1",
            ex=_PORT_RESERVATION_TTL_SECONDS,
        )
    except Exception as e:
        logger.warning("Port %d recreate-reservation failed-open (%s)", port, e)


def get_next_available_port(exclude: Optional[Set[int]] = None) -> int:
    """Allocate the next SSH port for a new agent container.

    A candidate must pass, in order:
      1. not used by any existing Trinity agent container (STRICT label scan —
         a Docker listing fault raises instead of degrading to the empty set);
      2. not in ``exclude`` (ports the caller already tried and failed to bind);
      3. `is_port_available(port)` — weak, netns-blind extra filter (see above);
      4. the per-port Redis reservation (`port_alloc:{port}`, SETNX + 600s TTL)
         as the LAST gate, so reservations never leak onto candidates the scan
         walks past (a host-bound port must not hold a 600s reservation).

    Guarantee, stated precisely (#2215): with Redis up, two concurrent callers
    structurally cannot be ASSIGNED the same port — the SETNX is the atomic
    arbiter. With Redis down (every lock in this codebase deliberately fails
    open, and they share one client, so every guard degrades together), a
    same-port assignment is *convergent-under-retry*: it is detected at bind
    time and resolved within the same create call by crud's bounded
    bind-conflict retry (D2), which re-allocates with the failed ports
    excluded. Do NOT build on "atomic, unconditionally".

    SETNX contention (False) means a concurrent allocator holds that candidate
    — scan on to the next. Only a RAISED Redis error fails open: warn and
    return the current candidate unreserved (D2 converges any resulting
    collision). Redis-down cost is one ~1s bounded connect per call —
    `get_breaker_redis` pins 1s socket timeouts and caches only on success.
    """
    existing_ports = _existing_agent_ports_strict()
    # Merge ONCE, before both scan loops, so exclusion binds the forward scan
    # AND the 2222-2500 fallback scan.
    existing_ports |= exclude or set()

    redis_client = get_breaker_redis()  # resolved once per call; None => unreserved

    def _first_allocatable(candidates) -> Optional[int]:
        for port in candidates:
            if port in existing_ports or not is_port_available(port):
                continue
            if redis_client is None:
                return port
            try:
                if _try_reserve_port(redis_client, port):
                    return port
            except Exception as e:
                logger.warning(
                    "Port reservation failed-open (%s) — returning %d unreserved",
                    e,
                    port,
                )
                return port
            # SETNX contention: a concurrent allocator holds this candidate —
            # keep scanning.
        return None

    # Start from max existing port + 1, or 2222 if no agents exist
    start_port = max(existing_ports or {2221}) + 1

    # Try up to 100 ports to find an available one
    port = _first_allocatable(range(start_port, start_port + 100))
    if port is None:
        # Fallback: if all sequential ports are taken, scan from base
        port = _first_allocatable(range(2222, 2500))
    if port is None:
        raise RuntimeError("No available ports in range 2222-2500")
    return port


# #2969: how `execute_command_in_container` enforces its `timeout`.
#
# docker-py's `exec_run` has no timeout, and it runs on
# `docker_utils._docker_executor` — 4 threads shared by every Docker operation
# in the backend. So the bound is applied twice, because the halves free
# different resources:
#   * an in-container `timeout -k EXEC_KILL_AFTER_S N` prefix ends the PROCESS,
#     which closes the exec stream and so frees the pool thread. SIGTERM at N
#     (GNU timeout also sends SIGCONT, so a `kill -STOP`ped process receives
#     it), then SIGKILL EXEC_KILL_AFTER_S later for one that ignores TERM.
#   * `asyncio.wait_for` frees the CALLER at N + EXEC_KILL_AFTER_S +
#     _EXEC_OUTER_GRACE_S. A thread blocked in `exec_run` cannot be cancelled,
#     so this half alone would leave the thread pinned — it is the backstop for
#     what the prefix cannot reach (a wedged daemon, an escaped descendant
#     holding the output pipe open, or the agent stopping `timeout` itself,
#     which runs as the exec's uid).
EXEC_KILL_AFTER_S = 5
_EXEC_OUTER_GRACE_S = 5
# GNU `timeout`'s documented exit status when the command timed out; the
# primitive reports its own outer-bound expiry with the same code.
EXEC_TIMEOUT_EXIT_CODE = 124
# `timeout` exits 128+9 when the `-k` escalation had to SIGKILL the command.
_EXEC_KILLED_EXIT_CODE = 137


def _format_seconds(value) -> str:
    value = float(value)
    return str(int(value)) if value.is_integer() else repr(value)


def _bounded_exec_argv(command, timeout) -> List[str]:
    """`command` (string or argv list) wrapped in an in-container `timeout`.

    A string is split with `shlex.split` — exactly what docker-py's
    `exec_create` does with a string `cmd` (`utils.split_command`) — so the
    command reaches the container as the same argv it always did; nothing is
    routed through a shell that was not there before.
    """
    import shlex

    argv = shlex.split(command) if isinstance(command, str) else list(command)
    return [
        "timeout",
        "-k", _format_seconds(EXEC_KILL_AFTER_S),
        _format_seconds(timeout),
        *argv,
    ]


async def execute_command_in_container(
    container_name: str,
    command: Union[str, List[str]],
    timeout: float = 60,
    *,
    environment: Optional[Dict[str, str]] = None,
    user: str = "developer",
) -> dict:
    """Execute a command in a Docker container, bounded by ``timeout``.

    Args:
        container_name: Name of the container (e.g., "agent-myagent")
        command: Command to execute — a string (split like docker-py splits
            it; no shell unless the command invokes one) or an argv list.
        timeout: Seconds the command may run (#2969). Enforced in the
            container by a ``timeout -k EXEC_KILL_AFTER_S N`` prefix, which
            ends the process and frees the Docker pool thread, and around the
            await by ``asyncio.wait_for``, which frees the caller. Must be
            positive: GNU ``timeout 0`` means "no timeout". The agent image
            must ship ``timeout`` (coreutils — the Debian base image does).
        environment: Per-exec env, sent in the Exec Create body — NOT argv
            (ent#615). This is how a credential reaches an in-container git
            without appearing in the process table.
        user: Container user to exec as. Defaults to the agent's own uid.
            ``user="root"`` is for the two cases that need it: installing
            root-owned platform files, and an exec whose ``environment``
            carries a credential the AGENT must not read — a same-uid process
            can read `/proc/<pid>/environ` for the life of the exec, a
            different-uid one cannot (`ssh_service.py` is the existing
            root-exec precedent).

    Returns:
        Dictionary with 'exit_code', 'output' and 'timed_out'. On a timeout
        ``timed_out`` is True and ``exit_code`` is non-zero — 124 (GNU
        ``timeout``'s code, also used when the outer bound fires) or 137 when
        the KILL escalation was needed — so a caller that only checks
        ``exit_code != 0`` treats it as an ordinary failure. ``timed_out`` is
        only claimed when the bound actually elapsed: a command that itself
        exits 124 early is not a timeout. Never raises for exec failures; a
        non-positive ``timeout`` raises ``ValueError`` (a programming error).
    """
    import asyncio

    from services.docker_utils import container_exec_run, container_get

    if timeout is None or float(timeout) <= 0:
        raise ValueError(
            f"execute_command_in_container needs a positive timeout, got {timeout!r}"
        )

    if not get_docker_client():
        return {"exit_code": 1, "output": "Docker client not available", "timed_out": False}

    loop = asyncio.get_running_loop()
    started = loop.time()

    async def _run() -> dict:
        container = await container_get(container_name)
        result = await container_exec_run(
            container,
            _bounded_exec_argv(command, timeout),
            user=user,
            environment=environment,
        )
        # result.output is bytes, decode to string
        output = result.output.decode('utf-8') if isinstance(result.output, bytes) else str(result.output)
        elapsed = loop.time() - started
        timed_out = (
            result.exit_code in (EXEC_TIMEOUT_EXIT_CODE, _EXEC_KILLED_EXIT_CODE)
            and elapsed >= float(timeout)
        )
        return {"exit_code": result.exit_code, "output": output, "timed_out": timed_out}

    try:
        return await asyncio.wait_for(
            _run(), timeout=float(timeout) + EXEC_KILL_AFTER_S + _EXEC_OUTER_GRACE_S
        )
    except asyncio.TimeoutError:
        # The in-container bound did not end the exec in time. The caller is
        # freed here; the pool thread may stay blocked until Docker returns.
        logger.warning(
            "[docker-exec] %s: exec exceeded its %ss bound and was abandoned "
            "(in-container timeout did not end it)",
            container_name, timeout,
        )
        return {
            "exit_code": EXEC_TIMEOUT_EXIT_CODE,
            "output": f"Command timed out after {timeout}s",
            "timed_out": True,
        }
    except docker.errors.NotFound:
        return {"exit_code": 1, "output": f"Container {container_name} not found", "timed_out": False}
    except Exception as e:
        return {"exit_code": 1, "output": f"Error executing command: {str(e)}", "timed_out": False}
