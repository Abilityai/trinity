#!/usr/bin/env python3
"""
Trinity Scheduler Service - Main Entry Point.

A standalone scheduler service for executing scheduled agent tasks.
Runs as a single-instance service with distributed locking.

Usage:
    python -m scheduler.main
    # or
    python src/scheduler/main.py
"""

import asyncio
import dataclasses
import logging
import signal
import sys
from datetime import datetime
from typing import Optional
from urllib.parse import urlparse, urlunparse

from aiohttp import web

from .config import config
from .models import ExecutionOrigin
from .service import SchedulerService, frame_webhook_context
from .utils import parse_scheduler_ts


def _redact_redis_url(url: str) -> str:
    """Strip the password from a redis:// URL before logging (Issue #589)."""
    try:
        parsed = urlparse(url)
        if not parsed.password:
            return url
        host = parsed.hostname or ""
        if parsed.port:
            host = f"{host}:{parsed.port}"
        netloc = f"{parsed.username}:***@{host}" if parsed.username else f":***@{host}"
        return urlunparse(parsed._replace(netloc=netloc))
    except Exception:
        return "redis://***"

# Configure logging
logging.basicConfig(
    level=getattr(logging, config.log_level),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger(__name__)


def _reviewed_version(value) -> datetime:
    """The schedule version a Run now names (`expected_updated_at`: the
    `updated_at` of the read the person reviewed, or of the read the backend
    decided the run's access on), as naive UTC, the form
    `Schedule.updated_at` has. Raises ValueError for anything that is not a
    readable timestamp: a version that cannot be read is refused, never taken
    as "no version"."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("expected_updated_at must be an ISO 8601 timestamp")
    return parse_scheduler_ts(value.strip())


class SchedulerApp:
    """
    Main application for the scheduler service.

    Manages:
    - Scheduler service lifecycle
    - Health check HTTP server
    - Graceful shutdown
    """

    def __init__(self):
        self.scheduler_service: Optional[SchedulerService] = None
        self.health_app: Optional[web.Application] = None
        self.health_runner: Optional[web.AppRunner] = None
        self._shutdown_event = asyncio.Event()
        # #1968: strong refs to the fire-and-forget trigger tasks. The loop keeps
        # only a weak one, and these tasks now own a held lock and a live
        # execution row — see `_trigger_handler` for why that matters.
        self._inflight_triggers: set = set()

    async def start(self):
        """Start the scheduler application."""
        logger.info("=" * 60)
        logger.info("Trinity Scheduler Service Starting")
        logger.info("=" * 60)
        logger.info(f"Database: {config.database_path}")
        logger.info(f"Redis: {_redact_redis_url(config.redis_url)}")
        logger.info(f"Health server: {config.health_host}:{config.health_port}")
        logger.info("=" * 60)

        # Initialize scheduler service
        self.scheduler_service = SchedulerService()

        # Start health server
        await self._start_health_server()

        # Initialize and run scheduler
        self.scheduler_service.initialize()

        # Fire any schedules missed while container was down (Issue #145)
        await self.scheduler_service.fire_missed_schedules()

        # Run until shutdown
        await self._run_until_shutdown()

    async def _start_health_server(self):
        """Start the health check HTTP server."""
        self.health_app = web.Application()
        self.health_app.router.add_get("/health", self._health_handler)
        self.health_app.router.add_get("/status", self._status_handler)
        self.health_app.router.add_get("/", self._root_handler)
        # Manual trigger endpoint - called by backend for manual schedule triggers
        self.health_app.router.add_post("/api/schedules/{schedule_id}/trigger", self._trigger_handler)

        self.health_runner = web.AppRunner(self.health_app)
        await self.health_runner.setup()

        site = web.TCPSite(
            self.health_runner,
            config.health_host,
            config.health_port
        )
        await site.start()

        logger.info(f"Health server started on {config.health_host}:{config.health_port}")

    async def _health_handler(self, request: web.Request) -> web.Response:
        """Health check endpoint."""
        if self.scheduler_service and self.scheduler_service.is_healthy():
            return web.json_response({"status": "healthy"})
        else:
            return web.json_response(
                {"status": "unhealthy"},
                status=503
            )

    async def _status_handler(self, request: web.Request) -> web.Response:
        """Detailed status endpoint."""
        if not self.scheduler_service:
            return web.json_response(
                {"error": "Scheduler not initialized"},
                status=503
            )

        status = self.scheduler_service.get_status()
        return web.json_response({
            "running": status.running,
            "jobs_count": status.jobs_count,
            "uptime_seconds": status.uptime_seconds,
            "last_check": status.last_check.isoformat(),
            "jobs": status.jobs
        })

    async def _root_handler(self, request: web.Request) -> web.Response:
        """Root endpoint with service info."""
        return web.json_response({
            "service": "Trinity Scheduler",
            "version": "1.0.0",
            "endpoints": {
                "/health": "Health check",
                "/status": "Detailed status",
                "/api/schedules/{schedule_id}/trigger": "Manual trigger (POST)"
            }
        })

    async def _trigger_handler(self, request: web.Request) -> web.Response:
        """
        Manual/webhook trigger endpoint.

        POST /api/schedules/{schedule_id}/trigger
        Optional JSON body: {
            "triggered_by": "manual" | "webhook",
            "source_user_id", "source_user_email", "source_agent_name",
            "source_mcp_key_id", "source_mcp_key_name",  # #1970, all optional
            "expected_updated_at",  # manual only: the version the run was decided on
            "reviewed_by_user_id"   # manual only: the person, when they reviewed it
        }

        With `expected_updated_at`, the run is built and dispatched from that
        version of the schedule or not at all: a schedule whose `updated_at` is
        another instant answers 409 `schedule_changed_since_review` and creates
        no row; one edited after the row is created fails that row before
        anything is sent (`_execute_schedule_with_lock`). `reviewed_by_user_id`
        becomes the run's person only once that version is confirmed, so a
        scheduler that does not compare versions never records the person as
        the run's. The answer then says `reviewed_version: true`.

        Triggers a schedule execution with the same flow as cron triggers,
        including activity tracking and WebSocket broadcasts.
        """
        schedule_id = request.match_info.get("schedule_id")
        if not schedule_id:
            return web.json_response(
                {"error": "schedule_id is required"},
                status=400
            )

        if not self.scheduler_service:
            return web.json_response(
                {"error": "Scheduler not initialized"},
                status=503
            )

        # Get schedule to validate it exists
        schedule = self.scheduler_service.db.get_schedule(schedule_id)
        if not schedule:
            return web.json_response(
                {"error": f"Schedule not found: {schedule_id}"},
                status=404
            )

        # Optional triggered_by from JSON body (webhook callers pass "webhook")
        # plus the #1970 caller attribution the backend forwards. Both are read
        # from the same body in one parse; a malformed body degrades to
        # "manual" + no attribution rather than failing the trigger — the run
        # itself must not depend on its audit metadata being well-formed.
        triggered_by = "manual"
        origin = ExecutionOrigin()
        context = None
        reviewed = None
        reviewer = None
        try:
            if request.content_type == "application/json" and request.content_length:
                body = await request.json()
                raw = body.get("triggered_by", "manual")
                if raw in ("manual", "webhook"):
                    triggered_by = raw
                origin = ExecutionOrigin.from_payload(body)
                # #4369: the backend forwards a webhook caller's context. It is
                # honoured on webhook triggers only.
                if triggered_by == "webhook" and isinstance(body.get("context"), str):
                    context = body["context"]
                if triggered_by == "manual":
                    reviewed = body.get("expected_updated_at")
                    reviewer = ExecutionOrigin.from_payload(
                        {"source_user_id": body.get("reviewed_by_user_id")}).user_id
        except Exception:
            pass  # malformed body — default to "manual"

        # The version the run was decided on (the one the person reviewed, or
        # the one the backend rated), compared as an instant with the schedule
        # this row is built from. Checked before the lock: a refusal
        # holds nothing. The run is handed the version, so the dispatch is
        # checked against it too.
        schedule_version = None
        if reviewed is not None:
            try:
                expected = _reviewed_version(reviewed)
            except (TypeError, ValueError):
                return web.json_response({
                    "code": "invalid_expected_updated_at",
                    "message": "The reviewed version of this schedule could not be read, so no run was started.",
                }, status=400)
            if expected != schedule.updated_at:
                logger.info(
                    f"Trigger for {schedule_id}: the version this run was decided on is not "
                    "the schedule's current one; no run started"
                )
                return web.json_response({
                    "code": "schedule_changed_since_review",
                    "message": ("This schedule changed after this run was requested, so no run was "
                                "started. Check the current version and run it again."),
                }, status=409)
            schedule_version = schedule.updated_at
            # The person who reviewed this version is the run's person.
            if reviewer is not None and origin.user_id is None:
                origin = dataclasses.replace(origin, user_id=reviewer)

        logger.info(
            f"Trigger received for schedule {schedule_id} ({schedule.name}) "
            f"triggered_by={triggered_by} "
            # Log the id, never the email: this line lands in Vector-captured
            # platform logs and an email is PII that the DB column already holds.
            f"source_user_id={origin.user_id} source_agent={origin.agent_name}"
        )

        # #1968: acquire the lock and create the execution row HERE, before
        # responding. Both facts the caller needs — whether the trigger took
        # effect, and which execution it produced — only exist after these two
        # steps, and the old handler answered before either had happened.
        #
        # It reported `"status": "triggered"` with no id even when the lock was
        # denied and nothing ran, so a suppressed trigger and a real one were
        # byte-identical to the caller. The MCP tool then interpolated the
        # missing key and told every agent `Execution started with ID
        # 'undefined'`.
        def _already_running(inflight):
            logger.warning(
                f"Trigger for {schedule_id} (triggered_by={triggered_by}): "
                "schedule already executing"
                + (f" (execution_id={inflight.id})" if inflight else "")
            )
            body = {
                "status": "already_running",
                "schedule_id": schedule_id,
                "schedule_name": schedule.name,
                "agent_name": schedule.agent_name,
                "message": (
                    f"Schedule is already executing: run {inflight.id} is in flight, "
                    "so no new run was started"
                    if inflight else "Schedule is already executing"
                ),
            }
            # #4892: the run the caller should follow instead — never an id of
            # its own, since nothing was started. Absent only while a cron fire
            # holds the lock before its row exists.
            if inflight:
                body["execution_id"] = inflight.id
            return web.json_response(body, status=409)

        lock = self.scheduler_service.lock_manager.try_acquire_schedule_lock(schedule_id)
        if not lock:
            return _already_running(
                self.scheduler_service.db.get_inflight_execution_for_schedule(schedule_id)
            )

        # From here the lock is HELD. Every path below must either hand it to
        # the background task or release it — a leak would wedge the schedule
        # until the Redis TTL expires.
        #
        # #4892: the lock covers only the dispatch — it is released once the
        # backend accepts the run, which then goes on for as long as the agent
        # takes. So a free lock does not mean no run is in flight: two triggers
        # half a second apart both got it and both ran. Read the schedule's
        # non-terminal run under the lock; check and create happen with no
        # await between them, so a concurrent trigger cannot slip in.
        try:
            inflight = self.scheduler_service.db.get_inflight_execution_for_schedule(
                schedule_id
            )
        except Exception as exc:
            lock.release()
            logger.error(f"Trigger for {schedule_id}: could not read in-flight runs: {exc}")
            return web.json_response(
                {"error": "Failed to read the schedule's runs"}, status=500
            )
        if inflight:
            lock.release()
            return _already_running(inflight)

        try:
            execution = self.scheduler_service.db.create_execution(
                schedule_id=schedule.id,
                agent_name=schedule.agent_name,
                message=frame_webhook_context(schedule.message, context),
                triggered_by=triggered_by,
                model_used=schedule.model,
                source_user_id=origin.user_id,
                source_user_email=origin.user_email,
                source_agent_name=origin.agent_name,
                source_mcp_key_id=origin.mcp_key_id,
                source_mcp_key_name=origin.mcp_key_name,
                chain_depth=origin.chain_depth,
                run_context=origin.run_context,
            )
        except Exception as exc:
            lock.release()
            logger.error(f"Trigger for {schedule_id}: could not create execution: {exc}")
            return web.json_response(
                {"error": "Failed to create execution record"}, status=500
            )

        if not execution:
            lock.release()
            logger.error(f"Trigger for {schedule_id}: could not create execution record")
            return web.json_response(
                {"error": "Failed to create execution record"}, status=500
            )

        # Execute in background, handing over the lock we already hold and the
        # row we already created.
        #
        # The strong reference is load-bearing, not defensive tidiness. The
        # event loop holds only a WEAK reference to a task, so a bare
        # `create_task(...)` whose result nobody keeps can be garbage-collected
        # mid-flight (the asyncio docs say so outright). That was survivable
        # before this change — a dropped task meant the run silently didn't
        # happen. It is not survivable now: the row and the lock are created
        # BEFORE the task, so a collected task strands a `running` execution
        # whose id the caller already holds and pins the schedule's lock until
        # its TTL. Same `_inflight` shape the #1083 result-callback path uses
        # (`agent_server/services/result_callback.py`).
        # Only a run that names a reviewed version is handed it, so the
        # signature stays unchanged for every other caller (as `context`).
        pinned = {"schedule_version": schedule_version} if schedule_version is not None else {}
        task = asyncio.create_task(
            self._execute_manual_trigger(
                schedule_id,
                triggered_by=triggered_by,
                origin=origin,
                lock=lock,
                execution=execution,
                context=context,
                **pinned,
            )
        )
        self._inflight_triggers.add(task)
        task.add_done_callback(self._inflight_triggers.discard)

        return web.json_response({
            "status": "triggered",
            "schedule_id": schedule_id,
            "execution_id": execution.id,
            "schedule_name": schedule.name,
            "agent_name": schedule.agent_name,
            "triggered_by": triggered_by,
            "message": "Execution started in background",
            **({"reviewed_version": True} if schedule_version is not None else {}),
        })

    async def _execute_manual_trigger(
        self,
        schedule_id: str,
        triggered_by: str = "manual",
        origin: Optional[ExecutionOrigin] = None,
        lock=None,
        execution=None,
        context: Optional[str] = None,
        schedule_version: Optional[datetime] = None,
    ):
        """Execute a manually or webhook-triggered schedule.

        #1968: `lock` and `execution` are acquired/created by `_trigger_handler`
        BEFORE it responds, so the response can carry a real `execution_id` and
        a denied lock can be reported as 409 instead of a false "triggered".
        Both are passed in rather than taken here; this coroutine's job is to
        run the schedule and, whatever happens, release the lock.

        They stay optional so the method keeps working if called without them
        (it then acquires its own lock, as before, and lets the service create
        the row) — a caller that forgets is degraded, not broken.

        Whichever way the lock arrived, this coroutine owns it from here and
        releases it exactly once. Structured as acquire-then-single-`finally`
        rather than a release in both the `finally` and an error branch: the
        second release is the dangerous one, since a lock re-acquired by the
        next run in between would be freed out from under it.
        """
        if lock is None:
            try:
                lock = self.scheduler_service.lock_manager.try_acquire_schedule_lock(
                    schedule_id
                )
            except Exception as exc:
                logger.error(f"Trigger for {schedule_id}: lock acquisition failed: {exc}")
                return
            if not lock:
                logger.warning(
                    f"Trigger for {schedule_id} (triggered_by={triggered_by}): "
                    "schedule already executing"
                )
                return

        # #4369: pass the webhook context only when there is one, so the
        # signature stays unchanged for every other caller.
        extra = {"context": context} if context else {}
        if schedule_version is not None:
            extra["schedule_version"] = schedule_version
        try:
            await self.scheduler_service._execute_schedule_with_lock(
                schedule_id,
                triggered_by=triggered_by,
                origin=origin,
                execution=execution,
                **extra,
            )
        except Exception as e:
            logger.error(
                f"Trigger execution failed for {schedule_id} (triggered_by={triggered_by}): {e}"
            )
        finally:
            lock.release()

    async def _run_until_shutdown(self):
        """Run the scheduler until shutdown signal."""
        from .config import config

        sync_interval = config.schedule_reload_interval
        heartbeat_interval = 30
        last_sync = datetime.utcnow()

        try:
            # Heartbeat and sync loop
            while not self._shutdown_event.is_set():
                if self.scheduler_service:
                    # Heartbeat
                    self.scheduler_service.lock_manager.set_heartbeat(
                        self.scheduler_service._instance_id
                    )

                    # Check if it's time to sync schedules
                    now = datetime.utcnow()
                    if (now - last_sync).total_seconds() >= sync_interval:
                        await self.scheduler_service._sync_schedules()
                        last_sync = now

                await asyncio.sleep(heartbeat_interval)
        except asyncio.CancelledError:
            pass

    async def shutdown(self):
        """Graceful shutdown."""
        logger.info("Initiating graceful shutdown...")
        self._shutdown_event.set()

        if self.scheduler_service:
            self.scheduler_service.shutdown()

        if self.health_runner:
            await self.health_runner.cleanup()

        logger.info("Scheduler service stopped")

    def setup_signal_handlers(self, loop: asyncio.AbstractEventLoop):
        """Setup signal handlers for graceful shutdown."""
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(
                sig,
                lambda s=sig: asyncio.create_task(self._signal_handler(s))
            )

    async def _signal_handler(self, sig):
        """Handle shutdown signals."""
        logger.info(f"Received signal {sig.name}, shutting down...")
        await self.shutdown()


async def main():
    """Main entry point."""
    app = SchedulerApp()

    loop = asyncio.get_running_loop()
    app.setup_signal_handlers(loop)

    try:
        await app.start()
    except Exception as e:
        logger.exception(f"Scheduler service error: {e}")
        await app.shutdown()
        sys.exit(1)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Scheduler interrupted")
        sys.exit(0)
