"""
Session JSONL cleanup service (SESSION_TAB_2026-04 Phase 4.2).

Bounded disk growth for the Session tab. Each agent's
``~/.claude/projects/-home-developer/<uuid>.jsonl`` accumulates one file
per Claude Code session that ever ran inside it. Deleting a session row
or hitting "Reset memory" leaves the JSONL behind unless we reap it.

Two paths feed the cleanup:

1. **Synchronous best-effort reap** triggered from the session router on
   user-initiated reset/delete. The router calls ``reap_jsonl(agent, uuid)``
   directly so the deletion happens within seconds of the user click.
   Best-effort — agent unreachable or rm failure is logged, never raised
   to the user.

2. **Periodic sweep** (every 6h, default) that diffs the on-disk JSONL set
   against the keep set: every resume handle currently stored for that agent,
   on an active ``agent_sessions`` row, on an ``enterprise_portal_sessions``
   (Workspace) thread (ent#358), on an open room's
   ``enterprise_room_participants`` row (#2610), **or** the agent's own
   ``/api/chat`` session (#2958). That last id lives in agent memory, not the
   DB, so the agent publishes it to ``CHAT_SESSION_MARKER_PATH`` and the sweep
   reads it over docker exec (bounded, as ``developer``). All four surfaces
   resume, so all four are live. JSONLs older than the age guard whose UUID is
   in none of them are deleted. Catches dropped synchronous reaps, externally-modified
   state, and any churn from fallback turns that orphaned a JSONL behind a
   fresh UUID.

   **Every surface that stores a ``--resume`` id must be unioned in here.** The
   omission is silent by construction — resuming keeps working until the sweep
   runs, and then the conversation is simply gone with no error anywhere. It
   has now shipped three times (ent#358 for Workspace threads, #2610 for rooms,
   #2958 for the agent's own chat), so treat a new resume-capable surface as
   owing a keep-set accessor on the same PR. Each source is read in its own try/except that ABORTS the sweep on
   failure: skipping a cycle costs disk, reaping against a partial keep set
   costs users their conversations.

The age guard (default 1h) prevents a race where a brand-new cold turn
writes a JSONL **before** the backend has updated
``cached_claude_session_id`` in the DB — the periodic sweep would
otherwise delete it and break the next resume.

**Issue #678 (JSONL persistence Option B):** the periodic sweep also
reaps headless task JSONLs by the same mechanism. Long-running headless
tasks (timeout > 600s) auto-enable JSONL persistence so the stdout-race
recovery code can fire (see ``headless_executor._setup_headless_command``).
Their UUIDs are never inserted into either sessions table, so they fall
out of the keep set automatically — after the 1h age guard, the next 6h
sweep cycle reaps them. No separate retention loop needed.

**Gemini CLI and Codex (trinity-enterprise#1845).** Their files are removed by a
script in the agent image, against the same keep set plus, for Codex, the threads
an execution row names (``services/runtime_conversation_sweep.py``).

This service uses ``execute_command_in_container`` (the same primitive
used by ``git_service.py``, ``ssh_service.py``, scheduler pre-check, and
the agent terminal) — no new agent-server endpoint needed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shlex
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple

from database import db
from services import runtime_conversation_sweep
from services.docker_service import execute_command_in_container, list_all_agents_fast

logger = logging.getLogger(__name__)


# Match a UUID at the start of a line (output of `find -printf '%f %T@\n'`).
_UUID_RE = re.compile(r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$", re.IGNORECASE)

# Default cwd inside the agent — matches the cwd Claude Code runs under.
# The directory name is the cwd path with `/` replaced by `-`.
_AGENT_CWD = "/home/developer"
_PROJECTS_DIR = "/home/developer/.claude/projects/-home-developer"

# #2958: where the agent publishes its own /api/chat session id. Must equal the
# agent server's `chat_session_marker.DEFAULT_MARKER_PATH`
# (tests/unit/test_2958_marker_path_parity.py).
CHAT_SESSION_MARKER_PATH = "/home/developer/.trinity/chat-session.json"
_NO_CHAT_SESSION = "__NO_CHAT_SESSION__"
# Bound on the marker read, enforced by `execute_command_in_container` (#2969) —
# a hung exec would otherwise stall the whole cycle.
_CHAT_MARKER_READ_TIMEOUT_S = 10
# `$` in `re.match` lets a trailing newline through; the marker reader uses
# `fullmatch` so a junk id can never widen the keep set.
_CHAT_SESSION_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)


class ChatSessionMarkerError(Exception):
    """The chat-session marker could not be read. Carries only the failure
    KIND — never marker content, which is agent-writable (#2958)."""

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


@dataclass
class SessionCleanupReport:
    """One cycle's outcome — emitted to logs and surfaced for /api/debug."""

    started_at: str = ""
    duration_ms: int = 0
    agents_scanned: int = 0
    jsonls_found: int = 0
    jsonls_kept_active: int = 0
    jsonls_kept_too_young: int = 0
    jsonls_deleted: int = 0
    runtime_files_deleted: int = 0  # Gemini CLI and Codex
    errors: int = 0
    per_agent: dict = field(default_factory=dict)


class SessionCleanupService:
    """Periodic JSONL reaper for the Session tab.

    Inject ``poll_interval_seconds`` and ``min_age_seconds`` for tests so
    the gating windows can be tightened without restarting the process.
    """

    def __init__(
        self,
        *,
        poll_interval_seconds: int = 6 * 3600,  # 6h per design doc Phase 4.2
        min_age_seconds: int = 3600,            # 1h race guard
    ) -> None:
        self.poll_interval_seconds = poll_interval_seconds
        self.min_age_seconds = min_age_seconds
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self._lock = asyncio.Lock()
        self.last_run_at: Optional[str] = None
        self.last_report: Optional[SessionCleanupReport] = None

    # ---- lifecycle ------------------------------------------------------

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop())
        logger.info(
            "[SessionCleanup] started — interval=%ds, age_guard=%ds",
            self.poll_interval_seconds,
            self.min_age_seconds,
        )

    def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            self._task = None
        logger.info("[SessionCleanup] stopped")

    async def _loop(self) -> None:
        # Skip the first immediate run on startup — give the platform a
        # minute to settle (other services are also spinning up).
        await asyncio.sleep(60)
        while self._running:
            try:
                await self.run_cycle()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.exception("[SessionCleanup] cycle failed: %s", e)
            try:
                await asyncio.sleep(self.poll_interval_seconds)
            except asyncio.CancelledError:
                raise

    # ---- main entry points ---------------------------------------------

    async def run_cycle(self) -> SessionCleanupReport:
        """One full sweep across all running agents."""
        if self._lock.locked():
            logger.debug("[SessionCleanup] cycle already in progress, skipping")
            return self.last_report or SessionCleanupReport()

        async with self._lock:
            return await self._run_cycle_inner()

    async def _run_cycle_inner(self) -> SessionCleanupReport:
        report = SessionCleanupReport(started_at=datetime.now(timezone.utc).isoformat())
        start = datetime.now(timezone.utc)

        try:
            all_agents = list_all_agents_fast()
        except Exception as e:
            logger.warning("[SessionCleanup] cannot list agents: %s", e)
            report.errors += 1
            self.last_report = report
            return report

        for agent in all_agents:
            agent_name = getattr(agent, "name", None)
            agent_status = getattr(agent, "status", None)
            # Only sweep running containers — `docker exec` against a stopped
            # container is wasted work (and the JSONLs persist on the volume
            # for the next start anyway).
            if not agent_name or agent_status != "running":
                continue
            try:
                per = await self._sweep_agent(agent_name)
                report.per_agent[agent_name] = per
                report.agents_scanned += 1
                report.jsonls_found += per["found"]
                report.jsonls_kept_active += per["kept_active"]
                report.jsonls_kept_too_young += per["kept_too_young"]
                report.jsonls_deleted += per["deleted"]
                report.runtime_files_deleted += per["runtime_deleted"]
                report.errors += per["errors"]
            except Exception as e:
                logger.exception(
                    "[SessionCleanup] agent=%s sweep failed: %s", agent_name, e
                )
                report.errors += 1

        report.duration_ms = int((datetime.now(timezone.utc) - start).total_seconds() * 1000)
        self.last_run_at = report.started_at
        self.last_report = report
        if report.jsonls_deleted > 0 or report.runtime_files_deleted > 0 or report.errors > 0:
            logger.info(
                "[SessionCleanup] cycle done — agents=%d found=%d deleted=%d "
                "runtime_deleted=%d kept_active=%d kept_young=%d errors=%d duration=%dms",
                report.agents_scanned,
                report.jsonls_found,
                report.jsonls_deleted,
                report.runtime_files_deleted,
                report.jsonls_kept_active,
                report.jsonls_kept_too_young,
                report.errors,
                report.duration_ms,
            )
        return report

    async def _chat_session_keep_id(self, container: str) -> Tuple[Optional[str], bool]:
        """#2958: the agent's own /api/chat session id (None if it has none), and
        whether the agent said so.

        The fourth keep-set source. The id lives in agent memory, so the agent
        writes it to ``CHAT_SESSION_MARKER_PATH`` after each successful chat
        turn. No marker is a normal None for the Claude Code files (a fresh agent,
        a reset, an old image). Gemini CLI and Codex write "none" down
        (``"session_id": null``), so there a missing marker means "unknown"
        (trinity-enterprise#1845). Anything else that is not a clean UUID
        RAISES, and the caller aborts that agent's sweep.

        Bounded: ``head -c 512`` caps the read, and the primitive enforces
        ``_CHAT_MARKER_READ_TIMEOUT_S`` in the container and around the await
        (#2969). Runs as ``developer``, never root.
        """
        path = shlex.quote(CHAT_SESSION_MARKER_PATH)
        command = (
            f"sh -c 'P={path}; if [ -f \"$P\" ]; then head -c 512 -- \"$P\"; "
            f"else echo {_NO_CHAT_SESSION}; fi'"
        )
        result = await execute_command_in_container(
            container, command, timeout=_CHAT_MARKER_READ_TIMEOUT_S, user="developer"
        )
        if result.get("timed_out"):
            raise ChatSessionMarkerError("marker_timeout")
        if result.get("exit_code") != 0:
            raise ChatSessionMarkerError("marker_exec_failed")
        output = (result.get("output") or "").strip()
        if output == _NO_CHAT_SESSION:
            return None, False
        try:
            data = json.loads(output)
        except ValueError:
            raise ChatSessionMarkerError("marker_invalid_json") from None
        session_id = data.get("session_id") if isinstance(data, dict) else None
        if isinstance(data, dict) and "session_id" in data and session_id is None:
            return None, True
        if not isinstance(session_id, str) or not _CHAT_SESSION_UUID_RE.fullmatch(session_id):
            raise ChatSessionMarkerError("marker_bad_uuid")
        return session_id, True

    async def _sweep_agent(self, agent_name: str) -> dict:
        """List on-disk JSONL UUIDs, diff against the keep set, reap."""
        per = {"found": 0, "kept_active": 0, "kept_too_young": 0, "deleted": 0,
               "runtime_deleted": 0, "errors": 0}

        try:
            keep_set = set(db.list_active_claude_session_ids(agent_name))
        except Exception as e:
            logger.warning(
                "[SessionCleanup] agent=%s could not load keep set: %s", agent_name, e
            )
            per["errors"] += 1
            return per

        # ent#358: Workspace threads resume too, so their cached UUIDs are just
        # as live as `agent_sessions`'. Omitting them would delete a JSONL an
        # hour after it was written and silently reset every Workspace
        # conversation — no error, no log, just an agent that forgot.
        #
        # A failure here ABORTS the sweep rather than reaping against a partial
        # keep set: skipping a cycle costs disk, reaping blind costs memory.
        try:
            from client_portal import db as portal_db
            keep_set.update(portal_db.list_active_claude_session_ids(agent_name))
        except Exception as e:
            logger.warning(
                "[SessionCleanup] agent=%s could not load Workspace keep set — "
                "skipping sweep rather than reaping against a partial set: %s",
                agent_name, e,
            )
            per["errors"] += 1
            return per

        # #2610: rooms are the THIRD surface that resumes. Each room stores a
        # per-(agent, room) handle in `enterprise_room_participants` and passes
        # it as `resume_session_id`, so those JSONLs are as live as the two
        # sets above — and were reaped an hour after they were written, which
        # made every multi-agent room fail its next mention with "No
        # conversation found with session ID". Same failure and the same
        # fail-closed rule as the Workspace half directly above.
        try:
            from shared_sessions import db as rooms_db
            keep_set.update(rooms_db.list_active_claude_session_ids(agent_name))
        except Exception as e:
            logger.warning(
                "[SessionCleanup] agent=%s could not load room keep set — "
                "skipping sweep rather than reaping against a partial set: %s",
                agent_name, e,
            )
            per["errors"] += 1
            return per

        # #3127: on a pull pilot each `/chat` session resumes its own Claude
        # conversation, cached on `chat_sessions`. Same fail-closed rule.
        try:
            from db.chat import ChatOperations
            keep_set.update(ChatOperations().list_active_claude_session_ids(agent_name))
        except Exception as e:
            logger.warning(
                "[SessionCleanup] agent=%s could not load chat keep set — "
                "skipping sweep rather than reaping against a partial set: %s",
                agent_name, e,
            )
            per["errors"] += 1
            return per

        container = f"agent-{agent_name}"

        # #2958: the FOURTH surface — the agent's own /api/chat session, which
        # resumes by id since the chat stopped using `--continue`. It is not in
        # any DB table, so it is read from the agent's marker file. Same
        # fail-closed rule as the three sources above; the log names the
        # failure kind only (marker content is agent-writable).
        try:
            chat_session_id, own_session_known = await self._chat_session_keep_id(container)
        except Exception as e:
            kind = e.kind if isinstance(e, ChatSessionMarkerError) else type(e).__name__
            logger.warning(
                "[SessionCleanup] agent=%s could not read the chat session marker "
                "(%s) — skipping sweep rather than reaping against a partial set",
                agent_name, kind,
            )
            per["errors"] += 1
            return per
        if chat_session_id:
            keep_set.add(chat_session_id)

        if own_session_known:
            removed, errors = await runtime_conversation_sweep.sweep(
                agent_name, container, keep_set, execute_command_in_container
            )
            per["runtime_deleted"] += removed
            per["errors"] += errors

        # `find -printf '%f %T@\n'` lists "<filename> <mtime_epoch>" pairs.
        # mtime is what we want for the age guard — modification time, not
        # creation, so a recently-resumed session counts as fresh.
        listing = await execute_command_in_container(
            container,
            f"sh -c 'find {shlex.quote(_PROJECTS_DIR)} -maxdepth 1 -type f -name \"*.jsonl\" "
            f"-printf \"%f %T@\\n\" 2>/dev/null || true'",
            timeout=30,
        )
        if listing.get("exit_code", 1) != 0:
            # Directory doesn't exist yet (no sessions ever), or container
            # isn't reachable. Either way, nothing to do.
            return per

        cutoff_epoch = (
            datetime.now(timezone.utc) - timedelta(seconds=self.min_age_seconds)
        ).timestamp()
        reap_paths: List[str] = []

        for line in (listing.get("output") or "").splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.rsplit(" ", 1)
            if len(parts) != 2:
                continue
            filename, mtime_str = parts
            if not filename.endswith(".jsonl"):
                continue
            uuid_part = filename[:-6]  # strip ".jsonl"
            if not _UUID_RE.match(uuid_part):
                continue
            per["found"] += 1

            if uuid_part in keep_set:
                per["kept_active"] += 1
                continue
            try:
                mtime = float(mtime_str)
            except ValueError:
                continue
            if mtime > cutoff_epoch:
                # Brand-new file (race window with cold turn that hasn't
                # cached yet). Skip this cycle; we'll catch it next time.
                per["kept_too_young"] += 1
                continue
            reap_paths.append(f"{_PROJECTS_DIR}/{filename}")

        if reap_paths:
            for path in reap_paths:
                rm = await execute_command_in_container(
                    container, f"rm -f {shlex.quote(path)}", timeout=10
                )
                if rm.get("exit_code") == 0:
                    per["deleted"] += 1
                else:
                    per["errors"] += 1
                    logger.warning(
                        "[SessionCleanup] agent=%s rm failed for %s: %s",
                        agent_name,
                        path,
                        (rm.get("output") or "")[:200],
                    )

        return per

    # ---- synchronous best-effort path (called from router) -------------

    async def reap_jsonl(self, agent_name: str, claude_session_id: str) -> bool:
        """Delete a single JSONL right now. Best-effort; never raises.

        Returns True if the rm succeeded, False on any failure (container
        unreachable, file already gone, permissions, etc.). The router
        logs the outcome but does not surface it to the user — the
        periodic sweep will retry.
        """
        if not claude_session_id or not _UUID_RE.match(claude_session_id):
            return False
        path = f"{_PROJECTS_DIR}/{claude_session_id}.jsonl"
        container = f"agent-{agent_name}"
        try:
            result = await execute_command_in_container(
                container, f"rm -f {shlex.quote(path)}", timeout=10
            )
            ok = result.get("exit_code") == 0
            if not ok:
                logger.warning(
                    "[SessionCleanup] reap_jsonl failed agent=%s uuid=%s: %s",
                    agent_name,
                    claude_session_id,
                    (result.get("output") or "")[:200],
                )
            return ok
        except Exception as e:
            logger.warning(
                "[SessionCleanup] reap_jsonl exception agent=%s uuid=%s: %s",
                agent_name,
                claude_session_id,
                e,
            )
            return False


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_session_cleanup_service: Optional[SessionCleanupService] = None


def get_session_cleanup_service() -> SessionCleanupService:
    global _session_cleanup_service
    if _session_cleanup_service is None:
        _session_cleanup_service = SessionCleanupService()
    return _session_cleanup_service
