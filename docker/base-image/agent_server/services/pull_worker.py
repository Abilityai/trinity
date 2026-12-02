"""Agent-side pull worker pool (#946 / #1081 Phase 2).

The **consumer** half of the pull / work-stealing coordination model
(``TARGET_ARCHITECTURE.md`` §"Coordination Model",
``MESSAGE_ENVELOPE_SCHEMA.md`` §3). Instead of the backend PUSHing a turn to
``/api/task``, an opted-in agent runs a bounded pool of workers that PULL:

  1. ``GET  /api/internal/next-task`` — atomically claim the oldest queued task
     for this agent (§3.1 claim response, or §3.2 empty).
  2. run the claimed turn through the runtime (``execute_headless``), then
  3. ``POST /api/internal/tasks/{execution_id}/result`` — report the typed
     terminal (§3.3) carrying the ``claim_token`` from the claim response, so the
     backend's compare-and-set terminal write (#1082) can dedup a re-delivery.

**Default OFF (the #1 safety property).** The pool starts ONLY when
``TRINITY_PULL_MODE`` is truthy for this agent (allowlist-injected by the backend,
see ``services/agent_service/pull_mode.py``). With the flag unset — every existing
agent — ``schedule_pull_workers`` registers no startup handler, no worker loop
runs, and the push path (``/api/task`` / ``/api/chat``) is byte-for-byte
unchanged.

**Invariant #5 mirror.** The HTTP/backoff/envelope machinery is modelled on
``result_callback.py`` (#1083) and ``heartbeat.py`` (#307): sleeps-first-style
loop, decorrelated-jitter backoff honoring a server ``Retry-After`` floor,
best-effort delivery to a lease deadline, and swallow-all so a backend blip never
kills a worker. The backend lease reaper is the final backstop for a terminal
that can't be delivered before the lease expires (re-delivery reuses the same
``execution_id``).

**Auth (least-privilege, #307/#1159).** Exactly like ``result_callback``/
``heartbeat``, the worker authenticates with the agent's OWN scoped MCP key
(``Authorization: Bearer ${TRINITY_MCP_API_KEY}``) — the key the platform already
injects into every agent. The two pull seams (``/api/internal/next-task`` +
``/api/internal/tasks/{id}/result``) accept that scoped key (validated via
``authorize_heartbeat``, an agent may act only on itself) as an alternate to the
internal secret, so no master secret is ever placed in an agent container.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional

import httpx
from fastapi import HTTPException

from ..state import agent_state

logger = logging.getLogger(__name__)

# Mirrors the backend slot_service.SLOT_TTL_BUFFER — grace between the turn
# timeout and the slot-lease TTL the reaper enforces (result_callback.py parity).
_SLOT_TTL_BUFFER_SECONDS = 300
_DEFAULT_TURN_TIMEOUT = 900          # headless default, mirrors /api/task
_DEFAULT_POOL_SIZE = 3               # matches agent_ownership.max_parallel_tasks default
_MAX_POOL_SIZE = 32                  # matches the #506 fleet ceiling range

_POLL_TIMEOUT = 15.0                 # per-attempt HTTP timeout (claim + result POST)
_BACKOFF_BASE = 1.0
_IDLE_BACKOFF_CAP = 15.0             # between polls when the queue is empty
_ERROR_BACKOFF_CAP = 30.0           # after a transport error (backend down)
_RESULT_BACKOFF_CAP = 60.0          # between result-POST retries

# Permanent result-POST rejects — retrying won't help (bad token/exec/body/auth).
# Mirrors result_callback._PERMANENT_STATUSES; here 409 = wrong/stale claim_token,
# 404 = unknown execution, 422 = malformed body.
_PERMANENT_STATUSES = frozenset({400, 401, 403, 404, 409, 413, 422})

# ---------------------------------------------------------------------------
# B6 fix (#1081): pre-delivery persistence of a completed pull terminal.
#
# A turn that COMPLETED (its §3.3 body built, its cost already spent) but hasn't
# 2xx'd its result POST yet used to be lost on container shutdown/deploy — the
# worker task was merely cancelled, so the row stayed `running` and the backend
# lease reaper re-ran the whole turn from scratch (wasting the spent work), up to
# poison-park. Fix: persist the body to disk BEFORE delivering and re-send any
# leftover on startup — the same durability pattern result_callback.py (#1083)
# uses for the fire-and-forget callback path. A SEPARATE dir from that module's
# ~/.trinity/pending-results so the two startup sweeps never claim each other's
# files. The backend CAS dedups a re-delivery via the claim_token carried in the
# persisted body, so a resend can't double-apply.
_PENDING_PULL_DIR = Path(os.path.expanduser("~/.trinity/pending-pull-results"))
_SWEEP_DEADLINE_SECONDS = 180.0        # bounded best-effort window for the startup resend
_SWEEP_INITIAL_JITTER_SECONDS = 60.0   # #1085: smear the t≈0 resend burst across a fleet restart
_SWEEP_PER_ENVELOPE_JITTER_SECONDS = 5.0
_SHUTDOWN_DRAIN_SECONDS = 5.0          # bounded settle for in-flight workers before teardown

# execution_id is backend-generated (urlsafe token / UUID) and used to build a
# filesystem path under _PENDING_PULL_DIR; validate it against that charset
# before persisting so a hostile value can never escape the dir (mirrors
# result_callback._SAFE_EXECUTION_ID).
_SAFE_EXECUTION_ID = re.compile(r"\A[A-Za-z0-9_-]{1,128}\Z")


def _is_safe_execution_id(execution_id: Any) -> bool:
    return bool(isinstance(execution_id, str) and _SAFE_EXECUTION_ID.match(execution_id))


def _persist_pull_result(execution_id: str, record: Dict[str, Any]) -> None:
    """Atomically write the pending pull terminal (tmp + rename) so a crash
    mid-write never leaves a half-JSON file the resend would choke on. The
    path-containment guard is inlined here, co-located with the write/replace
    sink, so a hostile execution_id is provably confined to _PENDING_PULL_DIR
    (CWE-022; CodeQL only honours a barrier in the same function as the sink).
    Best-effort: any failure is swallowed — persistence must never crash a turn.
    Mirrors ``result_callback._persist``."""
    try:
        _PENDING_PULL_DIR.mkdir(parents=True, exist_ok=True)
        base = os.path.normpath(str(_PENDING_PULL_DIR))
        dest = os.path.normpath(os.path.join(base, f"{execution_id}.json"))
        if dest != base and not dest.startswith(base + os.sep):
            raise ValueError(f"pending pull-result path escapes {base}: {execution_id!r}")
        tmp = f"{dest}.tmp"
        Path(tmp).write_text(json.dumps(record))
        Path(tmp).replace(dest)
    except Exception:  # noqa: BLE001 — persistence is best-effort
        logger.debug("[#1081] could not persist pending pull result %s", execution_id, exc_info=True)


def _delete_pull_result(execution_id: str) -> None:
    """Remove a delivered pending pull terminal. Containment guard inlined at the
    unlink sink so a hostile id can't unlink outside _PENDING_PULL_DIR (CWE-022).
    Best-effort: a containment failure is a no-op. Mirrors ``result_callback._delete``."""
    try:
        base = os.path.normpath(str(_PENDING_PULL_DIR))
        dest = os.path.normpath(os.path.join(base, f"{execution_id}.json"))
        if dest != base and not dest.startswith(base + os.sep):
            return
        Path(dest).unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        logger.debug("[#1081] could not delete pending pull result %s", execution_id, exc_info=True)


def _jittered_backoff(prev_sleep: float, cap: float) -> float:
    """Decorrelated-jitter backoff (AWS pattern), capped at ``cap``.

    ``sleep ∈ [base, max(base, prev) * 3]`` — self-paces AND spreads, so a pool
    (and a fleet) of pollers desynchronises rather than storming in lockstep.
    Duplicated from ``result_callback._jittered_backoff`` per Invariant #5's
    note that mirrored *policy* is vendored but utility math is not (the backend
    never inspects the worker's backoff)."""
    return min(cap, random.uniform(_BACKOFF_BASE, max(_BACKOFF_BASE, prev_sleep) * 3))


def _parse_retry_after(value: object) -> float:
    """Best-effort parse of an integer-seconds ``Retry-After`` (the only form the
    backend #1085 governor 503 emits) to a float floor. 0.0 on absence/non-int."""
    if not value:
        return 0.0
    try:
        return max(0.0, float(int(str(value).strip())))
    except (TypeError, ValueError):
        return 0.0


# ---------------------------------------------------------------------------
# Config gate — the load-bearing default-OFF property
# ---------------------------------------------------------------------------
def _pull_mode_enabled() -> bool:
    """Per-agent PULL_MODE flag. Default OFF: unset/false ⇒ no pool, push path
    untouched. Injected as ``TRINITY_PULL_MODE=true`` only for allowlisted pilot
    agents (backend ``services/agent_service/pull_mode.py``)."""
    return os.getenv("TRINITY_PULL_MODE", "false").strip().lower() == "true"


def _worker_creds_present() -> bool:
    return bool(os.getenv("TRINITY_BACKEND_URL") and os.getenv("TRINITY_MCP_API_KEY"))


def _pool_size() -> int:
    """Pool bound = the agent's ``max_parallel_tasks`` (injected as
    ``TRINITY_MAX_PARALLEL_TASKS``). Clamped to [1, 32]; falls back to the
    default on an unset/garbage value so the pool can never be size 0 or huge."""
    raw = os.getenv("TRINITY_MAX_PARALLEL_TASKS")
    try:
        n = int(raw) if raw else _DEFAULT_POOL_SIZE
    except (TypeError, ValueError):
        n = _DEFAULT_POOL_SIZE
    return max(1, min(n, _MAX_POOL_SIZE))


def _turn_timeout() -> int:
    raw = os.getenv("TRINITY_PULL_TURN_TIMEOUT")
    try:
        n = int(raw) if raw else _DEFAULT_TURN_TIMEOUT
    except (TypeError, ValueError):
        n = _DEFAULT_TURN_TIMEOUT
    return max(1, n)


def _resolve_turn_timeout(overrides: Dict[str, Any]) -> int:
    """The claimed row's own turn budget when the envelope carries one, else the
    pool default (#2317).

    The backend records a concrete ``timeout_seconds`` on every queued row
    (``backlog_service.enqueue`` — the caller's override, or the agent's
    ``execution_timeout_seconds``) and the PUSH path enforces it. Before #2317 the
    claim envelope never carried it and this pool ran every pulled turn to
    ``TRINITY_PULL_TURN_TIMEOUT`` instead, so a row asking for 60s got 900s.
    Fail-soft: a missing / non-numeric / non-positive value falls back to the
    pool default, never raises."""
    raw = overrides.get("timeout_seconds")
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return _turn_timeout()
    return n if n > 0 else _turn_timeout()


# ---------------------------------------------------------------------------
# Result body (§3.3 reply payload) construction
# ---------------------------------------------------------------------------
# status_code → typed pull error_code (MESSAGE_ENVELOPE_SCHEMA §4; lowercase, the
# code-enum string values). Mirrors result_callback._STATUS_MAP, translated to
# the pull taxonomy: unmapped/empty-result/generic failures fold to agent_error
# so a `failed` terminal always carries a code (§2.4 "required when failed").
_PULL_STATUS_MAP = {
    503: "auth",
    504: "timeout",
    502: "agent_error",
    429: "billing",
    422: "max_turns",
    500: "agent_error",
    # No 403 entry (trinity-enterprise#978 item 3): a turn refusal is read from
    # the typed body (`error_code: "turn_refused"`, below) and never from the
    # status alone, as on the push and `/chat` paths; a bare 403 is agent_error.
}


def _success_result_body(
    claim_token: Optional[str], response_text: str, raw_messages, metadata, session_id
) -> Dict[str, Any]:
    md = metadata.model_dump() if hasattr(metadata, "model_dump") else (metadata or {})
    return {
        "claim_token": claim_token,
        "status": "success",
        "content": response_text,
        "error_code": None,
        "cost": md.get("cost_usd"),
        "tokens": md.get("output_tokens"),
        "session_id": session_id,
        "execution_log": raw_messages,
        "metadata": md,
    }


def _failed_result_body_from_http(claim_token: Optional[str], exc: HTTPException) -> Dict[str, Any]:
    """Typed FAILED §3.3 body from the headless executor's HTTPException. The 502
    empty-result path carries a structured dict body with ``metadata`` (#678);
    other paths carry a string detail."""
    detail = exc.detail
    metadata: Dict[str, Any] = {}
    # #2887: the transcript and session id a structured failure body carries.
    execution_log = None
    session_id = None
    error_code = _PULL_STATUS_MAP.get(exc.status_code, "agent_error")
    if isinstance(detail, dict):
        error_msg = detail.get("message") or str(detail)[:500]
        if isinstance(detail.get("metadata"), dict):
            metadata = detail["metadata"]
        if isinstance(detail.get("execution_log"), list):
            execution_log = detail["execution_log"]
        if isinstance(metadata.get("session_id"), str) and metadata["session_id"]:
            session_id = metadata["session_id"]
        # #3012: a body that names its own class (the model-rejection 400) wins
        # over the status-code guess.
        if isinstance(detail.get("error_code"), str):
            error_code = detail["error_code"]
    else:
        error_msg = str(detail)[:500]
    return {
        "claim_token": claim_token,
        "status": "failed",
        "content": error_msg,
        "error_code": error_code,
        "cost": None,
        "tokens": None,
        "session_id": session_id,
        "execution_log": execution_log,
        "metadata": metadata,
    }


def _failed_result_body(claim_token: Optional[str], error: str) -> Dict[str, Any]:
    return {
        "claim_token": claim_token,
        "status": "failed",
        "content": (error or "error")[:500],
        "error_code": "agent_error",
        "cost": None,
        "tokens": None,
        "session_id": None,
        "execution_log": None,
        "metadata": {},
    }


# #4257: status codes already reported from the claim loop (warn-once per
# process). Module-level, so a pool of workers logs one line per code, not one
# per worker.
_NOTED_CLAIM_STATUS: set = set()

# #4257: how long a worker stays in the delivery retry loop before persisting
# the terminal and going back to polling. The loop used to retry until the
# lease deadline (turn timeout + 300 s), which parks ONE OF N workers with no
# runtime process running — three workers held this way is a pool that looks
# alive to the backend and claims nothing, and a queue that does not move. The
# envelope is already on disk by then (B6), so returning early loses nothing:
# the resend tick below and the backend's lease reaper both finish it.
_DELIVERY_IN_LOOP_SECONDS = float(os.getenv("PULL_DELIVERY_IN_LOOP_SECONDS", "90"))

# #4257: the persisted-terminal sweep also runs periodically, not only at boot.
# A bounded delivery that gives up needs something other than the next restart
# to retry it.
_RESEND_TICK_SECONDS = float(os.getenv("PULL_RESEND_TICK_SECONDS", "60"))

# #4635: the execution ids a worker of THIS process is delivering in-loop right
# now, counted per worker. The resend tick and the boot sweep leave them alone:
# that worker can still be answered "run it again on the next credential"
# (#3487), while a resend says it cannot follow a retry
# (`auth_override_capable: False`), which the backend answers with a terminal
# FAILED. One process of asyncio tasks, so a check and the file read after it
# run with nothing in between — no clock involved. Empty after a restart, so
# the boot resend still sends every leftover.
_DELIVERING_NOW: Dict[str, int] = {}


def _mark_delivering(execution_id: str) -> None:
    _DELIVERING_NOW[execution_id] = _DELIVERING_NOW.get(execution_id, 0) + 1


def _unmark_delivering(execution_id: str) -> None:
    left = _DELIVERING_NOW.get(execution_id, 0) - 1
    if left > 0:
        _DELIVERING_NOW[execution_id] = left
    else:
        _DELIVERING_NOW.pop(execution_id, None)


def _file_identity(path: Path):
    """`(inode, mtime_ns)` of a pending file, or None when it is gone. Every
    write is tmp + rename, so a rewritten file never keeps both."""
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns)


def _delivery_deadline(deadline: float, *, persisted: bool,
                       now: Optional[float] = None) -> float:
    """When the in-loop delivery attempt must stop (#4257).

    ``deadline`` is the lease deadline the caller is already bound by, on the
    `time.monotonic()` clock. The cap only ever SHORTENS it: a lease shorter
    than `_DELIVERY_IN_LOOP_SECONDS` still ends the attempt at the lease, and
    a long lease is cut to the window so the worker goes back to claiming.

    ``persisted`` is the gate. Without a safe execution id nothing is on disk,
    so giving up early WOULD drop spent work — that case keeps the full lease
    window and is deliberately not bounded.
    """
    if not persisted:
        return deadline
    started = time.monotonic() if now is None else now
    return min(deadline, started + _DELIVERY_IN_LOOP_SECONDS)


# ---------------------------------------------------------------------------
# Claim (GET /api/internal/next-task) — §3.1 / §3.2
# ---------------------------------------------------------------------------
async def _claim_once(
    client: httpx.AsyncClient, backend_url: str, mcp_key: str, agent_name: str, worker_id: str
) -> Optional[Dict[str, Any]]:
    """Short-poll one claim. Returns the §3.1 claim dict, or None for an empty
    queue (§3.2 ``{envelope: null}`` or 204) / any non-200 (treated as empty →
    the caller backs off). Raises only on a transport error (caller backs off)."""
    url = f"{backend_url}/api/internal/next-task"
    resp = await client.get(
        url,
        params={"agent_name": agent_name, "worker_id": worker_id},
        headers={"Authorization": f"Bearer {mcp_key}"},
    )
    if resp.status_code == 204:
        return None
    if resp.status_code >= 300:
        # #4257: this branch is where a stall HIDES. Any non-200 is treated as
        # "queue empty", so the worker sleeps and the rows stay queued — which
        # is exactly what a 403 from a `PULL_MODE_PILOT_AGENTS` /
        # `TRINITY_PULL_MODE` disagreement looks like from in here. At debug it
        # left no trace in the logs the incident was investigated from. WARNING
        # once per status code per process: the refusal repeats every poll, and
        # a line each would bury it. Status code only, never the bearer.
        if resp.status_code not in _NOTED_CLAIM_STATUS:
            _NOTED_CLAIM_STATUS.add(resp.status_code)
            logger.warning(
                "[#4257] next-task for %s refused with %s — treating the queue "
                "as empty and backing off. Queued rows will not move while this "
                "persists; if it is 403, the backend's PULL_MODE_PILOT_AGENTS "
                "and this container's TRINITY_PULL_MODE disagree "
                "(logged once per status per process)",
                worker_id, resp.status_code,
            )
        else:
            logger.debug("[#1081] next-task for %s got %s", worker_id, resp.status_code)
        return None
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001 — malformed body → treat as empty
        return None
    if not isinstance(data, dict) or not data.get("envelope"):
        return None  # §3.2 empty claim
    return data


# ---------------------------------------------------------------------------
# Result (POST /api/internal/tasks/{id}/result) — §3.3 / §3.4
# ---------------------------------------------------------------------------
async def _deliver_result(
    client: httpx.AsyncClient,
    execution_id: str,
    body: Dict[str, Any],
    backend_url: str,
    mcp_key: str,
    deadline_monotonic: float,
    reply_sink: Optional[list] = None,
) -> bool:
    """POST the §3.3 terminal, retrying with capped decorrelated-jitter backoff
    until the lease deadline. Returns True on a 2xx (delivered) OR a permanent
    4xx (no point retrying); False only when the deadline passed — the backend
    lease reaper then re-queues (same ``execution_id``), so no work is lost.
    Mirrors ``result_callback._deliver``.

    #3487: ``reply_sink`` receives the 2xx reply body — where a ``retry``
    instruction comes back. One delivery function, so a caller (or a test) that
    replaces it still replaces every delivery."""
    url = f"{backend_url}/api/internal/tasks/{execution_id}/result"
    headers = {"Authorization": f"Bearer {mcp_key}"}
    prev_sleep = _BACKOFF_BASE
    while True:
        retry_after_floor = 0.0
        try:
            resp = await client.post(url, json=body, headers=headers)
            if resp.status_code < 300:
                logger.info("[#1081] result for %s delivered (%s)", execution_id, resp.status_code)
                if reply_sink is not None:
                    try:
                        reply = resp.json()
                    except Exception:  # noqa: BLE001 — a 2xx with no JSON is still delivered
                        reply = None
                    if isinstance(reply, dict):
                        reply_sink.append(reply)
                return True
            if resp.status_code in _PERMANENT_STATUSES:
                logger.warning(
                    "[#1081] result for %s permanently rejected (%s) — giving up",
                    execution_id, resp.status_code,
                )
                return True
            # Transient (incl. the #1085 governor 503). Honor Retry-After as a floor.
            retry_after_floor = _parse_retry_after(resp.headers.get("Retry-After"))
            logger.warning("[#1081] result for %s got %s — will retry", execution_id, resp.status_code)
        except Exception:  # noqa: BLE001 — transport error → retry until deadline
            logger.debug("[#1081] result POST for %s failed", execution_id, exc_info=True)

        now = time.monotonic()
        if now >= deadline_monotonic:
            logger.warning(
                "[#1081] result for %s not delivered before lease deadline — "
                "backend lease reaper is the backstop", execution_id,
            )
            return False
        backoff = max(_jittered_backoff(prev_sleep, _RESULT_BACKOFF_CAP), retry_after_floor)
        prev_sleep = min(_RESULT_BACKOFF_CAP, backoff)
        backoff = min(backoff, max(0.0, deadline_monotonic - now))  # never sleep past deadline
        await asyncio.sleep(backoff)


# ---------------------------------------------------------------------------
# Claim → run → report
# ---------------------------------------------------------------------------
async def _run_and_report(
    claim: Dict[str, Any],
    client: httpx.AsyncClient,
    backend_url: str,
    mcp_key: str,
    agent_name: str,
) -> None:
    """Run a claimed turn through the runtime, then deliver the typed terminal.

    Session handling (DESIGN CHOICE — confirm): the #946 pilot is agent→agent
    stateless (envelope ``payload.session_id`` null ⇒ cold headless turn). When a
    ``session_id`` IS present the worker resumes it (``resume_session_id`` +
    ``persist_session``), matching the SESSION_TAB ``--resume`` convention — the
    minimal reversible reading of the schema's "presence ⇒ persist/resume"."""
    from ..services.execution_env import auto_memory_spawn_kwargs
    from ..services.runtime_adapter import get_runtime
    from .process_registry import get_process_registry

    execution_id = claim.get("execution_id")
    claim_token = claim.get("claim_token")
    envelope = claim.get("envelope") or {}
    payload = envelope.get("payload") or {}
    message = payload.get("message") or ""
    session_id = payload.get("session_id")
    overrides = payload.get("task_overrides") or {}
    turn_timeout = _resolve_turn_timeout(overrides)
    # #3114: a turn queued by the backend's `execute_task` carries the push
    # payload's `persist_session` and `images`. Older rows carry neither, so
    # persistence falls back to "a session id means resume and persist".
    persist_session = payload.get("persist_session")
    if persist_session is None:
        persist_session = bool(session_id)

    runtime = get_runtime()
    # #3487: this worker can run a refused turn again on another credential —
    # said on every result, so the backend walks the pool only for workers
    # that will follow its retry instruction.
    capable = _auth_override_capable(runtime)
    # Delivery window = the slot-lease TTL, fixed at the claim: a retry runs
    # under the SAME claim and lease, so it never extends it.
    # #2317: keyed to the POOL's budget, not the row's — honouring a short
    # per-task timeout must not also shrink the result-delivery retry window
    # (the backend lease derives from the agent's execution_timeout, not the row's).
    deadline = time.monotonic() + max(turn_timeout, _turn_timeout()) + _SLOT_TTL_BUFFER_SECONDS
    override = None

    registry = get_process_registry()
    while True:
        # #3114: a claimed turn is ACCEPTED-not-spawned until the runtime starts it.
        # Registered as pending, `/api/executions/{id}/terminate` reaches it in that
        # window (#2433): the cancel is recorded, the turn is skipped (or killed at
        # spawn) and reported `cancelled` below.
        registry.register_pending(
            execution_id, timeout_seconds=turn_timeout, metadata={"type": "pull"},
        )
        agent_state.record_task_start()
        # #4156: a turn serving someone other than the owner (Claude only).
        spawn_kwargs: Dict[str, Any] = dict(auto_memory_spawn_kwargs(runtime, payload.get("disable_auto_memory")))
        if override is not None:
            spawn_kwargs["auth_override"] = override
        try:
            if execution_id and registry.was_terminated(execution_id):
                raise HTTPException(status_code=409, detail="Execution cancelled before it started")
            response_text, raw_messages, metadata, ran_session_id = await runtime.execute_headless(
                prompt=message,
                model=overrides.get("model"),
                allowed_tools=overrides.get("allowed_tools"),
                system_prompt=overrides.get("system_prompt"),
                timeout_seconds=turn_timeout,
                max_turns=overrides.get("max_turns"),
                execution_id=execution_id,
                resume_session_id=session_id,
                persist_session=bool(persist_session),
                images=payload.get("images") or None,
                **spawn_kwargs,
            )
            body = _success_result_body(claim_token, response_text, raw_messages, metadata, ran_session_id)
            finish_success: Optional[bool] = True
        except asyncio.CancelledError:
            # Shutdown mid-turn — record the finish, let cancellation propagate.
            agent_state.record_task_finish(success=False)
            raise
        except HTTPException as exc:
            finish_success = False
            body = _failed_result_body_from_http(claim_token, exc)
        except Exception as exc:  # noqa: BLE001 — any failure must still report a terminal
            finish_success = False
            body = _failed_result_body(claim_token, str(exc) or type(exc).__name__)
        finally:
            # #2433: promoted at spawn; dropped here if it never spawned.
            registry.discard_pending(execution_id)

        terminated = bool(execution_id and registry.was_terminated(execution_id))
        # #679 / #3114: a terminated turn reports `cancelled` (result_callback
        # parity). Auth and rate-limit terminals keep their class so the breaker
        # and SUB-003 still see them. #3618: a failed body's `content` is the
        # failure text, so it is replaced; a finished turn keeps its reply.
        if terminated and body.get("error_code") not in ("auth", "billing"):
            body = {**body, "status": "cancelled", "error_code": None}
            if finish_success is not True:
                body["content"] = "Execution terminated by user"
            finish_success = None
        body = _with_walk_metadata(body, capable=capable, override=override, terminated=terminated)

        agent_state.record_task_finish(success=finish_success)

        # B6 fix (#1081): persist the completed terminal to disk BEFORE attempting
        # delivery, so a shutdown/deploy mid-POST doesn't drop already-spent work
        # (the row would stay `running` → the lease reaper re-runs the turn from
        # scratch). If a CancelledError arrives inside the delivery below, it
        # propagates before _delete_pull_result is reached, so the file survives and
        # the startup resend delivers it. Gated on a safe execution_id so a hostile
        # value can't escape _PENDING_PULL_DIR; an unsafe/absent id skips persistence
        # (unchanged pre-B6 behaviour — never a path build from untrusted input).
        persisted = _is_safe_execution_id(execution_id)
        if persisted:
            _persist_pull_result(execution_id, {"execution_id": execution_id, "body": body})

        # #3487: a refused attempt may be answered "run it again". While it is
        # being reported there is no process and no pending entry, so a
        # terminate would find nothing and the next attempt would spawn anyway.
        # Hold the turn as pending across the report: a cancel landing here is
        # recorded and the next attempt is skipped and reported `cancelled`.
        hold = capable and not terminated and body.get("status") != "success"
        if hold:
            registry.register_pending(
                execution_id, timeout_seconds=turn_timeout, metadata={"type": "pull"},
            )
        replies: list = []
        if persisted:
            # #4635: the file is this worker's while it delivers it — the resend
            # tick skips it. Nothing awaits between the write above and this
            # line, so no sweep can see the file unmarked.
            _mark_delivering(execution_id)
        try:
            # #4257: bound the in-loop window to `_DELIVERY_IN_LOOP_SECONDS`,
            # never past the lease deadline. Past it the terminal is already
            # persisted (above), so the worker returns to claiming and the
            # resend tick / lease reaper deliver it. `persisted` is the gate:
            # without a safe execution id nothing is on disk, and giving up
            # early there WOULD drop spent work — so that case keeps the full
            # lease-deadline window.
            delivery_deadline = _delivery_deadline(deadline, persisted=persisted)
            delivered = await _deliver_result(
                client, execution_id, body, backend_url, mcp_key, delivery_deadline,
                reply_sink=replies,
            )
        except BaseException:
            if hold:
                registry.discard_pending(execution_id)
            raise
        finally:
            # Delivered, gave up or raised: from here a file still on disk is
            # the resend tick's to send.
            if persisted:
                _unmark_delivering(execution_id)
        if delivered and persisted:
            _delete_pull_result(execution_id)

        # #3487: the backend may answer a refused attempt with "run it again on
        # this credential". Only a capable, un-terminated worker follows it.
        retry = (replies[-1] if replies else {}).get("retry") if delivered else None
        if not (capable and not terminated and isinstance(retry, dict) and retry.get("claim_token")):
            if hold:
                registry.discard_pending(execution_id)
            return
        claim_token = retry["claim_token"]
        override = _build_auth_override(retry.get("auth_override"), runtime)
        timeout = retry.get("timeout_seconds")
        if isinstance(timeout, (int, float)) and timeout > 0:
            # Never longer than the limit this claim was given.
            turn_timeout = min(turn_timeout, int(timeout))
        logger.warning(
            "[#3487] %s: re-running pulled turn %s (attempt %s) on %s",
            agent_name, execution_id, retry.get("attempt"),
            override.kind() if override is not None else "the baseline credential",
        )


def _auth_override_capable(runtime) -> bool:
    """True when this runtime can run one spawn on a per-spawn credential (#3487)."""
    return bool(getattr(runtime, "supports_auth_override", False))


def _build_auth_override(raw, runtime):
    """The retry's credential as the runtime's `AuthOverride`, staged for log
    redaction before anything can print it — exactly as `/api/task` does
    (`routers.chat._accept_auth_override`). None for the baseline. Never logs it."""
    if not isinstance(raw, dict) or not _auth_override_capable(runtime):
        return None
    from ..models import AuthOverride
    from ..utils.credential_sanitizer import add_credential_value

    try:
        override = AuthOverride(**raw)
    except Exception:  # noqa: BLE001 — a malformed instruction runs on the baseline
        logger.warning("[#3487] malformed auth_override in a retry — running on the baseline")
        return None
    if override.kind() is None:
        return None
    add_credential_value(override.secret())
    return override


def _with_walk_metadata(body: Dict[str, Any], *, capable: bool, override, terminated: bool) -> Dict[str, Any]:
    """Tell the backend what this attempt can do and what it ran on (#3487):
    `auth_override_capable`, the credential kind it applied (the pull analogue
    of the `X-Trinity-Auth-Override` header), and whether the user terminated
    it. Failure bodies carry this too — a refusal is exactly where it matters."""
    md = dict(body.get("metadata") or {})
    md["auth_override_capable"] = capable
    if override is not None:
        md["auth_override"] = override.kind()
    if terminated:
        md["terminated"] = True
    return {**body, "metadata": md}


# ---------------------------------------------------------------------------
# Worker loop + pool wiring
# ---------------------------------------------------------------------------
async def run_worker(worker_id: str, backend_url: str, mcp_key: str, agent_name: str) -> None:
    """One worker: claim → (run + report) → immediately re-claim; back off with
    capped jitter when the queue is empty or the backend is unreachable. Swallows
    every non-cancellation exception so a blip never kills the worker (mirrors
    heartbeat). Because a worker awaits its turn INLINE, a pool of N workers can
    hold at most N concurrent turns — the pool size IS the concurrency bound."""
    logger.info("[#1081] pull worker %s started", worker_id)
    idle = _BACKOFF_BASE
    async with httpx.AsyncClient(timeout=_POLL_TIMEOUT) as client:
        while True:
            try:
                claim = await _claim_once(client, backend_url, mcp_key, agent_name, worker_id)
                if claim is not None:
                    idle = _BACKOFF_BASE
                    await _run_and_report(claim, client, backend_url, mcp_key, agent_name)
                    continue  # drain fast under load
                idle = _jittered_backoff(idle, _IDLE_BACKOFF_CAP)
                await asyncio.sleep(idle)
            except asyncio.CancelledError:
                logger.info("[#1081] pull worker %s stopping", worker_id)
                raise
            except Exception:  # noqa: BLE001 — never let a blip kill the worker
                logger.debug("[#1081] pull worker %s loop error", worker_id, exc_info=True)
                idle = _jittered_backoff(idle, _ERROR_BACKOFF_CAP)
                await asyncio.sleep(idle)


def schedule_pull_workers(app) -> None:
    """Attach startup/shutdown handlers that run the pull pool — ONLY when
    PULL_MODE is on for this agent AND the worker creds are present. Default OFF:
    when ``TRINITY_PULL_MODE`` is unset/false this returns immediately, registers
    no startup handler, and no worker ever runs (the provable no-op that keeps
    every existing agent's push path unchanged). Mirrors ``schedule_heartbeat``."""
    if not _pull_mode_enabled():
        logger.info(
            "[#1081] pull mode OFF (TRINITY_PULL_MODE unset/false) — worker pool not started"
        )
        return
    if not _worker_creds_present():
        logger.warning(
            "[#1081] pull mode ON but TRINITY_BACKEND_URL / TRINITY_MCP_API_KEY missing "
            "— worker pool not started"
        )
        return

    tasks_ref: list = []

    @app.on_event("startup")
    async def _start_pull_workers() -> None:
        backend_url = os.getenv("TRINITY_BACKEND_URL")
        mcp_key = os.getenv("TRINITY_MCP_API_KEY")
        agent_name = agent_state.agent_name
        size = _pool_size()
        for i in range(size):
            worker_id = f"{agent_name}#w{i + 1}"
            tasks_ref.append(
                asyncio.create_task(run_worker(worker_id, backend_url, mcp_key, agent_name))
            )
        logger.info("[#1081] pull pool started: %d worker(s) for agent %s", size, agent_name)

    @app.on_event("shutdown")
    async def _stop_pull_workers() -> None:
        for task in tasks_ref:
            task.cancel()
        if not tasks_ref:
            return
        # Bounded drain: let cancellation propagate so each worker unwinds its
        # in-flight turn cleanly (record_task_finish, any persisted terminal is
        # already flushed to disk). The real durability guarantee is the
        # pre-delivery persistence in _run_and_report — a completed body is on
        # disk BEFORE _deliver_result — so this is only a graceful settle, not the
        # safety net. Keep it short; never block shutdown.
        try:
            await asyncio.wait_for(
                asyncio.gather(*tasks_ref, return_exceptions=True),
                timeout=_SHUTDOWN_DRAIN_SECONDS,
            )
        except Exception:  # noqa: BLE001 — timeout / any error must not block shutdown
            logger.debug("[#1081] pull worker drain did not settle in time", exc_info=True)


# ---------------------------------------------------------------------------
# Startup resend — deliver terminals left on disk by a crash / shutdown (B6)
# ---------------------------------------------------------------------------
async def resend_pending_pull_results() -> None:
    """Best-effort: re-POST every persisted pull terminal once. A turn that
    completed but whose result POST never landed (shutdown/deploy mid-delivery)
    is delivered here — the backend CAS dedups on the ``claim_token`` in the
    persisted body, so a re-delivery can't double-apply. Mirrors
    ``result_callback.resend_pending_results`` (#1083)."""
    if not _worker_creds_present() or not _PENDING_PULL_DIR.exists():
        return
    # #1085 A2: one-shot initial jitter so ~N agents restarting together smear the
    # t≈0 resend burst over a window instead of a synchronized spike on the
    # /api/internal/tasks/{id}/result endpoint.
    await asyncio.sleep(random.uniform(0, _SWEEP_INITIAL_JITTER_SECONDS))
    backend_url = os.getenv("TRINITY_BACKEND_URL")
    mcp_key = os.getenv("TRINITY_MCP_API_KEY")
    try:
        pending = sorted(_PENDING_PULL_DIR.glob("*.json"))
    except Exception:  # noqa: BLE001
        return
    async with httpx.AsyncClient(timeout=_POLL_TIMEOUT) as client:
        for path in pending:
            # small per-envelope jitter so one agent's many terminals don't fire
            # back-to-back in a tight loop.
            await asyncio.sleep(random.uniform(0, _SWEEP_PER_ENVELOPE_JITTER_SECONDS))
            execution_id = path.stem
            if _DELIVERING_NOW.get(execution_id):
                # #4635: a worker here is delivering this one in-loop and may be
                # told to retry it; its own delivery removes the file, or leaves
                # it for the next tick once the worker gives up.
                continue
            identity = _file_identity(path)
            try:
                record = json.loads(path.read_text())
            except Exception:  # noqa: BLE001 — corrupt/partial file: drop it
                logger.debug("[#1081] dropping unreadable pending pull result %s", execution_id, exc_info=True)
                _delete_pull_result(execution_id)
                continue
            body = record.get("body")
            if not isinstance(body, dict):
                _delete_pull_result(execution_id)
                continue
            deadline = time.monotonic() + _SWEEP_DEADLINE_SECONDS
            # #3487: a restarted worker no longer holds the claim it would need
            # to follow a retry instruction, so it must not ask for one.
            body = {**body, "metadata": {**(body.get("metadata") or {}), "auth_override_capable": False}}
            delivered = await _deliver_result(client, execution_id, body, backend_url, mcp_key, deadline)
            # #4635: only the file this sweep sent. Its delivery can retry for
            # minutes, and a worker that re-claimed the requeued row (same
            # execution id) may have written a fresh terminal under this name.
            if delivered and identity is not None and _file_identity(path) == identity:
                _delete_pull_result(execution_id)


# #4257: the periodic resend tasks this process owns, so shutdown can cancel
# them (one per app; a list rather than a single slot so a test that wires two
# apps does not leak the first).
_RESEND_TASKS: list = []


def schedule_pending_pull_result_resend(app) -> None:
    """Attach a startup handler that re-sends leftover persisted pull terminals.
    Gated only on worker creds (mirrors ``schedule_pending_result_resend``), NOT
    on ``TRINITY_PULL_MODE``: a completed turn's terminal must still be delivered
    even if the agent's pull flag was flipped off between the crash and the
    restart. For an agent that never ran the pull pool, _PENDING_PULL_DIR simply
    doesn't exist, so ``resend_pending_pull_results`` returns immediately — a
    provable no-op (no worker, no pending files ⇒ nothing to do)."""
    if not _worker_creds_present():
        return

    @app.on_event("startup")
    async def _resend_pull_on_startup() -> None:
        # #4257: and again every `_RESEND_TICK_SECONDS`, because the bounded
        # in-loop delivery now gives up on purpose. Boot-only, a terminal the
        # worker stopped retrying would wait for the next restart (or for the
        # backend lease reaper to re-RUN the turn, paying for spent work
        # twice). One task per process; it swallows everything and is
        # cancelled with the app.
        #
        # #4643: the boot sweep runs inside this task, ahead of the first tick,
        # so its 0-60 s jitter delays only the resend — uvicorn serves nothing
        # (`/health` included) until this startup handler returns.
        async def _resend_pull_periodically() -> None:
            try:
                await resend_pending_pull_results()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — never break the tick
                logger.debug("[#1081] startup pending pull-result resend failed",
                             exc_info=True)
            while True:
                await asyncio.sleep(_RESEND_TICK_SECONDS)
                try:
                    await resend_pending_pull_results()
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 — a blip never kills the tick
                    logger.debug("[#4257] periodic pull-result resend failed",
                                 exc_info=True)

        task = asyncio.create_task(_resend_pull_periodically())
        _RESEND_TASKS.append(task)

    @app.on_event("shutdown")
    async def _stop_pull_resend_tick() -> None:
        while _RESEND_TASKS:
            _RESEND_TASKS.pop().cancel()
