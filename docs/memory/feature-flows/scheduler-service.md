# Feature: Dedicated Scheduler Service

> **Status**: Implemented
> **Created**: 2026-01-13
> **Priority**: HIGH
> **Requirement**: Fixes duplicate execution bug in multi-worker deployments

---

## Overview

The Dedicated Scheduler Service is a standalone Python service that executes scheduled agent tasks. It replaces the previous embedded scheduler in the backend to fix the duplicate execution bug that occurred when running multiple uvicorn workers.

**Key Features**:
- **Single-instance design** - Only one scheduler runs, preventing duplicates
- **Distributed locking** - Redis locks ensure exactly-once execution
- **Independent deployment** - Can be scaled/monitored separately from API workers
- **Health endpoints** - Kubernetes-ready health checks

---

## User Story

As a **platform administrator**, I want **scheduled tasks to execute exactly once** so that **agents do not receive duplicate commands and billing is accurate**.

---

## Architecture

```
+------------------------------------------------------------------+
|                        Trinity Platform                            |
+------------------------------------------------------------------+
|                                                                    |
|  +------------------+    +------------------+    +--------------+  |
|  |     Backend      |    |    Scheduler     |    |    Agent     |  |
|  |  (API + Task     |    |   (singleton)    |    |  Containers  |  |
|  |   Execution)     |    |   1 replica      |    |              |  |
|  +--------+---------+    +--------+---------+    +------+-------+  |
|           |                       |                     ^          |
|           |   CRUD operations     | POST /api/internal/ |          |
|           |                       | execute-task        |          |
|           v                       v                     |          |
|  +------------------+    +------------------+           |          |
|  |     SQLite       |    |      Redis       |    Backend calls     |
|  |  - Schedules     |<---|  - Locks         |    agent /api/task   |
|  |  - Executions    |    |  - Events        |    via TaskExec-     |
|  +------------------+    |  - Heartbeats    |    utionService      |
|                          +------------------+                      |
+------------------------------------------------------------------+
```

**Data Flow**:
1. Backend writes agent schedule CRUD to the DB (`agent_schedules`)
2. Scheduler reads schedules from SQLite on startup
3. APScheduler triggers jobs at cron times
4. Scheduler acquires Redis lock before execution
5. For **agent schedules**: Scheduler calls backend's `POST /api/internal/execute-task` which routes through `TaskExecutionService` for slot management, activity tracking, agent HTTP call, and credential sanitization
6. The scheduler sends no event of its own; the backend broadcasts the run's start and end as `agent_activity` (see [Flow 4](#flow-4-live-signals))

---

## Entry Points

- **Service Startup**: `python -m scheduler.main`
- **Health Check**: `GET http://localhost:8001/health`
- **Status Endpoint**: `GET http://localhost:8001/status`
- **Manual Trigger**: `POST http://localhost:8001/api/schedules/{schedule_id}/trigger`
- **Docker**: `docker-compose up scheduler`

---

## Source Files

| Category | File | Purpose |
|----------|------|---------|
| Entry | `src/scheduler/main.py` | SchedulerApp, signal handlers, health server, manual trigger endpoint |
| Core | `src/scheduler/service.py` | SchedulerService with APScheduler integration |
| Config | `src/scheduler/config.py` | Environment-based configuration |
| Models | `src/scheduler/models.py` | Schedule, ScheduleExecution, Reminder, SchedulerStatus |
| Database | `src/scheduler/database.py` | SQLite read/write operations |
| Locking | `src/scheduler/locking.py` | Redis distributed locks |
| Docker | `docker/scheduler/Dockerfile` | Container definition |
| Docker | `docker/scheduler/requirements.txt` | Python dependencies |
| Docker | `docker/scheduler/docker-compose.test.yml` | Standalone testing |
| Tests | `tests/scheduler_tests/*.py` | Unit and integration tests |

---

## Configuration

**Location**: `src/scheduler/config.py:13-94`

| Variable | Default | Description |
|----------|---------|-------------|
| `DATABASE_PATH` | `/data/trinity.db` | SQLite database path |
| `REDIS_URL` | `redis://redis:6379` | Redis connection URL |
| `LOCK_TIMEOUT` | `600` | Lock expiration in seconds (10 min) |
| `LOCK_AUTO_RENEWAL` | `true` | Auto-renew locks during execution |
| `HEALTH_PORT` | `8001` | Health check server port |
| `HEALTH_HOST` | `0.0.0.0` | Health check server bind address |
| `DEFAULT_TIMEZONE` | `UTC` | Default timezone for schedules |
| `SCHEDULE_RELOAD_INTERVAL` | `60` | Seconds between schedule sync checks |
| `AGENT_TIMEOUT` | `900` | Default agent request timeout (15 min) |
| `POLL_INTERVAL` | `10` | Seconds between DB polls for async task completion (SCHED-ASYNC-001) |
| `DISPATCH_TIMEOUT` | `30` | HTTP deadline for the scheduler→backend `POST /api/internal/execute-task` round-trip (dispatch only; the async endpoint returns ~instantly). Reaching it means the backend did not respond — outcome is **UNKNOWN**, not "rejected" (#1022) |
| `PRE_CHECK_TIMEOUT` | `70` | HTTP deadline for the scheduler→backend pre-check call (agent-side hook is 60s; 10s headroom). Fail-open (#1022) |
| `READINESS_CHECK_TIMEOUT` | `5` | HTTP deadline for the scheduler→backend readiness verdict on a cron seat brief (trinity-enterprise#689; the backend bounds its template read at 3 s). Fail-open |
| `MISFIRE_GRACE_TIME` | `3600` | Seconds after a missed trigger that APScheduler will still execute (Issue #145) |
| `BACKEND_URL` | `http://backend:8000` | Backend API URL for task dispatch and reminders |
| `INTERNAL_API_SECRET` | _(empty)_ | Shared secret for backend internal API auth (C-003) |
| `LOG_LEVEL` | `INFO` | Logging verbosity |

---

## Flow 1: Service Startup

**Trigger**: Container starts or `python -m scheduler.main`

```
main.py:265                     main.py:51                      service.py:80
asyncio.run(main())   -->       SchedulerApp.start()   -->      SchedulerService.initialize()
                                |                               |
                                v                               v
                                Start health server             Load enabled agent schedules
                                (aiohttp on :8001)              |
                                |                               |
                                v                               |
                                main.py:68                      Detect missed schedules (Issue #145)
                                initialize()                    |
                                |                               v
                                v                               |
                                main.py:71                      |
                                fire_missed_schedules()         v
                                |                               Add CronTrigger jobs
                                v                               Add EVENT_JOB_MAX_INSTANCES listener
                                Run heartbeat/sync loop         |
                                (30s heartbeat, 60s sync)       v
                                                                scheduler.start()
```

**Key Code** (`service.py:80-141`):
```python
def initialize(self):
    """Initialize the scheduler and load all enabled schedules."""
    if self._initialized:
        return

    # Create scheduler with memory job store
    jobstores = {'default': MemoryJobStore()}
    self.scheduler = AsyncIOScheduler(jobstores=jobstores, timezone=pytz.UTC)

    # Load all enabled agent schedules from database
    schedules = self.db.list_all_enabled_schedules()

    # Detect missed schedules BEFORE _add_job overwrites next_run_at (Issue #145)
    self._missed_schedules = self._get_missed_schedules(schedules)

    for schedule in schedules:
        self._add_job(schedule)
        self._schedule_snapshot[schedule.id] = (schedule.enabled, ...)

    # Add listener for skipped executions (max_instances reached)
    self.scheduler.add_listener(self._on_job_max_instances, EVENT_JOB_MAX_INSTANCES)

    self.scheduler.start()
    self._initialized = True
    self._start_time = datetime.utcnow()
```

**Missed Schedule Recovery** (`service.py:142-194`, `service.py:209-222`):
On startup, `_get_missed_schedules()` detects schedules whose `next_run_at` is in the past but within the `misfire_grace_time` window. After initialization, `fire_missed_schedules()` fires catch-up executions for each.

---

## Flow 2: Agent Schedule Execution (Cron Trigger)

**Trigger**: APScheduler CronTrigger fires at scheduled time

```
APScheduler                     service.py:597                  locking.py:221
CronTrigger fires   -->         _execute_schedule()   -->       try_acquire_schedule_lock()
                                |                               |
                                v                               v (if acquired)
                                Check lock                      DistributedLock.acquire()
                                |                               Redis SET NX EX
                                |                               |
                                v (if locked)                   v
                                Skip execution                  _execute_schedule_with_lock()
                                Log "already running"           |
                                                                v
                                                                database.py:196
                                                                create_execution()
                                                                INSERT schedule_executions
                                                                |
                                                                v
                                                                Publish "started" event
                                                                |
                                                                v
                                                                _call_backend_execute_task()
                                                                POST /api/internal/execute-task
                                                                (backend TaskExecutionService)
                                                                |
                                                                v
                                                                If async accepted:
                                                                  spawn _poll_and_finalize() task
                                                                  return "dispatched" immediately
                                                                  (Issue #132: fire-and-forget)
                                                                |
                                                                v
                                                                Update last_run_at immediately
                                                                (for missed-schedule detection)
                                                                |
                                                                v
                                                                lock.release()
                                                                Job function returns
                                                                |
                                                                v (background)
                                                                _poll_and_finalize() polls DB
                                                                Publish "completed" event
```

**Lock Acquisition** (`service.py:597-613`):
```python
async def _execute_schedule(self, schedule_id: str):
    """
    Execute a scheduled task.
    This is called by APScheduler when a schedule is due.
    Uses distributed locking to prevent duplicate executions.
    """
    lock = self.lock_manager.try_acquire_schedule_lock(schedule_id)
    if not lock:
        logger.info(f"Schedule {schedule_id} already being executed by another instance")
        return

    try:
        await self._execute_schedule_with_lock(schedule_id)
    finally:
        lock.release()
```

**Execution Logic** (`service.py:615-758`):
```python
async def _execute_schedule_with_lock(self, schedule_id: str, triggered_by: str = "schedule"):
    """Execute schedule after acquiring lock."""
    schedule = self.db.get_schedule(schedule_id)
    if not schedule:
        return

    if not schedule.enabled and triggered_by == "schedule":
        return

    # Check if agent has autonomy enabled (only for cron-triggered)
    if triggered_by == "schedule" and not self.db.get_autonomy_enabled(schedule.agent_name):
        return

    # Create execution record
    execution = self.db.create_execution(...)

    try:
        # Delegate to backend's TaskExecutionService
        result = await self._call_backend_execute_task(...)

        status = result.get("status", ExecutionStatus.FAILED)
        if status == ExecutionStatus.SUCCESS:
            # Update schedule last run time
            ...
        else:
            # Log error, detect auth failures
            ...

    except Exception as e:
        # SCHED-ASYNC-001: Check DB before overwriting — if backend already
        # finalized, preserve status instead of marking as 'failed'
        current = self.db.get_execution(execution.id)
        if current and current.status != ExecutionStatus.RUNNING:
            pass  # Don't overwrite
        else:
            self.db.update_execution_status(execution_id=execution.id, status=ExecutionStatus.FAILED, ...)
```

**Backend Task Delegation** (`_call_backend_execute_task`):

Uses async fire-and-forget dispatch (SCHED-ASYNC-001):
1. `POST /api/internal/execute-task` with `async_mode=True` and the configured dispatch deadline (`config.dispatch_timeout`, env `DISPATCH_TIMEOUT`, default 30s — was a literal before #1022)
2. If backend accepts (`{"status": "accepted", "async_mode": true}`), poll DB
3. Backward compatible: if backend returns sync result, use directly

A dispatch `httpx.TimeoutException` is re-raised as a **named, non-blank** error (`"dispatch to /api/internal/execute-task timed out after {N}s ({TimeoutType}) — outcome unknown"`) *before* it can reach the generic `except` handler. The outcome is genuinely unknown: the backend spawns the background task before replying (`internal.py`), so a dispatch timeout may mean the task is already running and will surface as an orphan recovered by the cleanup service. This closes the #1022 silent-failure — bare `httpx` timeouts stringify to `''`, which previously persisted as a blank `error`. Defense-in-depth: `_describe_exception()` normalizes any other blank-stringifying exception (falls back to the type name) across every execution and retry error path.

**DB Polling** (`service.py:835-887`):
```python
async def _poll_execution_completion(self, execution_id, timeout_seconds):
    """Poll DB every config.poll_interval seconds until status != 'running'."""
    deadline = time.monotonic() + float(timeout_seconds) + 60
    while time.monotonic() < deadline:
        await asyncio.sleep(config.poll_interval)
        execution = self.db.get_execution(execution_id)
        if execution and execution.status != ExecutionStatus.RUNNING:
            return {
                "execution_id": execution.id,
                "status": execution.status,
                "response": execution.response,
                ...
            }
    raise Exception(f"Polling deadline exceeded for execution {execution_id}")
```

---

## Flow 3: Distributed Locking

**Purpose**: Prevent duplicate executions across multiple scheduler instances or restarts

**Redis Key Pattern**: `scheduler:lock:schedule:{schedule_id}`

```
locking.py:21                   Redis                           locking.py:129
DistributedLock()   -->         SET key token NX EX 600   -->   _renewal_loop()
|                               |                               |
v                               v (if NX succeeds)              v (every 300s)
acquire() returns True          Lock acquired                   EXPIRE key 600
|                                                               (auto-renewal)
v
_start_renewal()
(background thread)

...execution happens...

locking.py:92
release()           -->         Lua script:
                                if GET key == token
                                  DEL key
                                else
                                  0 (not our lock)
```

**Lock Implementation** (`locking.py:55-90`):
```python
def acquire(self, blocking: bool = False, blocking_timeout: float = None) -> bool:
    import secrets
    self._lock_token = secrets.token_hex(16)

    if blocking:
        end_time = time.time() + (blocking_timeout or self.timeout)
        while time.time() < end_time:
            if self._try_acquire():
                self._start_renewal()
                return True
            time.sleep(0.1)
        return False
    else:
        if self._try_acquire():
            self._start_renewal()
            return True
        return False

def _try_acquire(self) -> bool:
    return self.redis.set(self.name, self._lock_token, nx=True, ex=self.timeout)
```

**Auto-Renewal** (`locking.py:129-154`):
```python
def _renewal_loop(self):
    """Background thread that renews the lock."""
    renewal_interval = self.timeout / 2
    while not self._stop_renewal.wait(renewal_interval):
        script = """
        if redis.call("get", KEYS[1]) == ARGV[1] then
            return redis.call("expire", KEYS[1], ARGV[2])
        else
            return 0
        end
        """
        result = self.redis.eval(script, 1, self.name, self._lock_token, self.timeout)
        if not result:
            break
```

---

## Flow 4: Live Signals

**The scheduler sends no events** (#4813). It used to publish `schedule_execution_*` events on a Redis pub/sub channel that had no subscriber; the publisher and its `PUBLISH_EVENTS` setting are removed.

```
service.py                          Backend                          Clients
_call_backend_execute_task() -->    TaskExecutionService      -->    /ws, /ws/events
POST /api/internal/execute-task     activity_service                 agent_activity
                                    (dispatch activity)              (chat_start)
```

| What happens | Live signal | Where to read it |
|--------------|-------------|------------------|
| A run starts | `agent_activity`: `activity_type: "chat_start"`, `activity_state: "started"`, `details.triggered_by`, `details.execution_id` | the event |
| A run ends | `agent_activity` for the same `activity_id`: `activity_state` `completed` / `failed` / `cancelled` | the event |
| A run is skipped | none | `GET /api/agents/{name}/executions` lists it with `status: "skipped"`; the reason is in `error` on `GET /api/agents/{name}/schedules/{schedule_id}/executions` and `GET /api/agents/{name}/executions/{execution_id}` (MCP: `get_schedule_executions` with a `schedule_id`) |
| A run never reaches dispatch (refused at admission, or cancelled while still queued) | none; a queued run's start event is sent when a worker claims it | the executions API, as above |

Payloads: [scheduling.md](scheduling.md#websocket-events). A new live signal from the scheduler is a call to an internal backend route (the pattern `POST /api/internal/schedule-retry-dropped` follows), and the backend broadcasts it through the event bus (Invariant #10); it never goes from the scheduler straight to Redis: `tests/unit/test_4813_scheduler_publishes_nothing.py` holds that.

---

## Flow 5: Periodic Schedule Sync

**Purpose**: Detect new/updated/deleted schedules without container restart

**Trigger**: Every 60 seconds (configurable via `SCHEDULE_RELOAD_INTERVAL`)

```
main.py:211                   service.py:345                  service.py:362
_run_until_shutdown() -->     _sync_schedules()      -->      _sync_agent_schedules()
(main loop)                   |                                |
|                             v                                v
v                             _sync_agent_schedules()          Compare DB with _schedule_snapshot
heartbeat (30s)               _reconcile_reminders()           Build current_state from list_all_schedules()
|                                                              Detect: new / deleted / updated
v                                                              Update APScheduler jobs
check sync_interval                                            Update snapshot
(>= 60s since last?)
```

**Agent Schedule Sync** (`service.py:362-424`):
```python
async def _sync_agent_schedules(self):
    """Sync agent schedules with database."""
    all_schedules = self.db.list_all_schedules()

    # Build current state map: schedule_id -> (enabled, updated_at_iso)
    current_state = {}
    for schedule in all_schedules:
        current_state[schedule.id] = (schedule.enabled, schedule.updated_at.isoformat())

    # Detect changes
    snapshot_ids = set(self._schedule_snapshot.keys())
    current_ids = set(current_state.keys())

    # New schedules (add jobs)
    for schedule_id in (current_ids - snapshot_ids):
        if schedule.enabled:
            self._add_job(schedule)
        self._schedule_snapshot[schedule_id] = current_state[schedule_id]

    # Deleted schedules (remove jobs)
    for schedule_id in (snapshot_ids - current_ids):
        self._remove_job(schedule_id)
        del self._schedule_snapshot[schedule_id]

    # Updated schedules (enabled/disabled or cron changed)
    for schedule_id in (snapshot_ids & current_ids):
        if old_state != new_state:
            # Re-add job with updated config
```

**Invariant — run-time writes must not bump `updated_at`** (Issue #420):

The sync loop compares `(enabled, updated_at)` to detect config changes. `update_schedule_run_times()` therefore writes `last_run_at` / `next_run_at` only — they must NOT touch `updated_at`. Bumping it produced a self-triggering loop where each sync tick saw its own previous `_add_job` write, flagged every schedule as "updated", and re-registered all N jobs once per tick. Legitimate config edits still bump `updated_at` via `update_schedule()` / `set_schedule_enabled()` in the backend, so user-initiated changes are still detected.

---

## Flow 6: Manual Trigger (via Dedicated Scheduler)

**Purpose**: Manual schedule triggers are routed through the dedicated scheduler for consistent locking and activity tracking.

**Trigger**: User clicks "Run Now" button in UI or API call

```
Backend API                      Scheduler Service              Backend Internal API
POST /api/agents/{name}/         POST /api/schedules/           POST /api/internal/
    schedules/{id}/trigger       {id}/trigger                   execute-task
|                                |                               |
v                                v                               v
schedules.py:trigger_schedule    main.py:136                     TaskExecutionService
  -> httpx.post to scheduler       _trigger_handler()              execute_task()
                                   -> validate schedule
                                   -> expected_updated_at (manual only, optional):
                                      unreadable -> 400 invalid_expected_updated_at
                                      another instant than schedule.updated_at
                                        -> 409 schedule_changed_since_review (no lock, no row)
                                      matched: reviewed_by_user_id (if any) is the row's person
                                   -> lock, create the row from this schedule
                                   -> create_task(_execute_manual_trigger, schedule_version=...)
                                   -> return immediately

                                   main.py:191
                                   _execute_manual_trigger()
                                     -> acquire lock
                                     -> _execute_schedule_with_lock(triggered_by="manual")
                                       -> re-read; with a schedule_version that is no longer
                                          schedule.updated_at: fail the row, send nothing
                                       -> POST /api/internal/execute-task
```

**Endpoint**: `POST /api/schedules/{schedule_id}/trigger` (scheduler service port 8001)

**The reviewed version.** The backend forwards `expected_updated_at` when the person sent the version they reviewed, and when a run that carries the caller on a schedule someone else created needs holding to the version it was rated on (see `scheduling.md` → Run now). On a run with more access than the schedule's own, the person rides `reviewed_by_user_id`, which `_trigger_handler` makes the row's `source_user_id` only after the version matched, answering `reviewed_version: true`; a scheduler that predates the comparison ignores the field, so the run is the schedule's own. Only a run that names a version is handed `schedule_version`, so the call into `_execute_schedule_with_lock` is unchanged for every other trigger. The comparison is `parse_scheduler_ts` (naive UTC) against `Schedule.updated_at`.

**Response**:
```json
{
  "status": "triggered",
  "schedule_id": "abc123",
  "schedule_name": "Daily Report",
  "agent_name": "my-agent",
  "message": "Execution started in background"
}
```

---

## Flow 7: Activity Tracking (via TaskExecutionService)

**Purpose**: Create `agent_activities` records for Timeline dashboard visibility

**Trigger**: Both cron-triggered and manual schedule executions

> **Note**: Activity tracking for scheduled executions is handled automatically by `TaskExecutionService` when the scheduler calls `POST /api/internal/execute-task`. The scheduler no longer calls activity tracking endpoints directly.

```
Scheduler Service                     Backend Internal API
_execute_schedule_with_lock()   -->   POST /api/internal/execute-task
|                                     {agent_name, message, ..., async_mode: true}
v                                     |
<-- 200 accepted (immediate) <---     Backend spawns background task:
|                                       TaskExecutionService.execute_task()
v                                         -> activity_service.track_activity(CHAT_START)
_poll_execution_completion()              -> POST to agent /api/task
  polls DB every 10s                      -> activity_service.complete_activity()
  until status != "running"               -> slot_service.release_slot()
|                                         -> update execution status in DB
v
Returns result from DB
```

---

## Flow 8: Skipped Execution Recording (Issue #46)

**Purpose**: Record executions dropped due to APScheduler's max_instances=1 constraint

**Trigger**: APScheduler fires `EVENT_JOB_MAX_INSTANCES` when a job is skipped

```
APScheduler                     service.py:488                  database.py:237
EVENT_JOB_MAX_INSTANCES  -->    _on_job_max_instances()  -->    create_skipped_execution()
|                               |                               |
v                               v                               v
Job skipped because             Parse job_id prefix:            INSERT with status='skipped'
max_instances=1 reached         "schedule_" -> agent            duration_ms=0
                                other -> warning only           error=skip_reason
                                |
                                v
                                _record_skipped_agent_schedule()
                                service.py:512
```

**Handler** (`service.py:488-511`):
```python
def _on_job_max_instances(self, event: JobExecutionEvent):
    job_id = event.job_id
    if job_id.startswith("schedule_"):
        schedule_id = job_id[len("schedule_"):]
        self._record_skipped_agent_schedule(schedule_id)
    else:  # reminder_* jobs share this listener
        logger.warning(f"Unknown job_id format for skipped job: {job_id}")
```

**No live event** (#4813): the `skipped` row is the record. Its `error` column holds the reason, returned by `GET /api/agents/{name}/schedules/{schedule_id}/executions` and `GET /api/agents/{name}/executions/{execution_id}`.

---

## Flow 9: Automatic Retry (RETRY-001)

**Location**: `src/scheduler/service.py:1074-1132`

Failed scheduled executions can be automatically retried with configurable delay.

### Configuration

| Field | Default | Range | Description |
|-------|---------|-------|-------------|
| `max_retries` | 0 | 0-5 | Max retry attempts (0=disabled; opt-in) |
| `retry_delay_seconds` | 60 | 30-600 | Delay between retries |

Both new and existing schedules default to 0 (opt-in). Flipped from `1` to `0` in
#476 because retries amplified load during multi-hour subscription outages
without typically adding value — scheduled agents catch up on the next cron
tick. Users opt in (1-5) when a missed tick is genuinely costly.

### Retry Flow

```
Execution fails → _maybe_schedule_retry()
    ├─ Skip SKIPPED / CANCELLED, and rows the lease reaper poison-parked
    │    (`error` starts with `poison_lease` — already with the operator, #2845)
    ├─ Skip a turn-limit failure (#3993): the push row's "Task exceeded turn
    │    limit:" text or the pull row's `[max_turns]` prefix. The same task under
    │    the same cap stops at the same place, so a retry only repeats it.
    ├─ Check schedule.max_retries > 0
    ├─ Check attempt_number <= max_retries
    ├─ Calculate delay (2x for 429/rate-limit, capped at 300s)
    ├─ Persist: DB schedule_retry(execution_id, retry_scheduled_at)
    └─ Schedule: APScheduler DateTrigger → _execute_retry()

_execute_retry() fires:
    ├─ Clear retry_scheduled_at from original execution
    ├─ Verify schedule still exists and enabled
    ├─ Retry of a cron fire (or an unreadable original) — the fire's gates (#3363):
    │    ├─ autonomy off → dropped, no row (as on cron)
    │    └─ git-sync freeze → skipped row (triggered_by="retry", reason), no dispatch
    │    (a retry of a manual / webhook run is not gated, as that run was not;
    │     neither branch moves next_run_at — a retry consumes no cron window)
    ├─ Create new execution record (triggered_by="retry", attempt_number=N+1),
    │    copying the original's attribution (#1970). The backend rates a retry
    │    that names a schedule as that schedule's own run, never as that person
    │    (`turn_tier_service._rating_person`), so the message, model and tools
    │    read when it was armed run with the schedule's access.
    └─ Call _call_backend_execute_task(deliver_to_workspace_email=schedule's, #3363)
         └─ on exception: FAILED only if the row is still `running`
            (CAS — a pull pilot may already have queued it, #2845)
```

`retry` is dispatched exactly like the cron fire it retries (async + DB poll), so
it is in both `_AUTONOMOUS_TRIGGERS` (an unresolved command alerts) and
`PULL_REACHABLE_TRIGGERS` (a pilot claims it from the durable queue) — #2845. A
retry is a new row, so it starts with its own `redelivery_count`; RETRY-001
attempts and lease re-deliveries are counted separately. Outside dispatch, a retry also reads as the scheduled work it is: the
client Workspace ledger's `work_kind` maps it to `schedule`, and the
first-autonomous-success milestone (ent#437) counts it (#3363).

### Execution Record Fields

| Field | Purpose |
|-------|---------|
| `attempt_number` | Which attempt (1=first try, 2=first retry) |
| `retry_of_execution_id` | Links to original execution for grouping |
| `retry_scheduled_at` | When retry fires (for restart recovery) |

### Restart Recovery

On startup, `_recover_pending_retries()` queries executions with `status='pending_retry'` and reschedules their APScheduler jobs.

### In-flight runs across a restart (#4410)

The poll task that follows a run lives in the scheduler process, and it is what applies retry and validation when the run ends. `_spawn_poll` therefore records each run it follows in the Redis hash `scheduler:followed_executions` (execution id → agent name and poll budget). A poll that ends on its own removes its entry; a poll cancelled by shutdown, or lost to a kill, leaves it.

On startup, `_recover_followed_executions()` starts a poll again for every recorded run, including one that reached its terminal while the scheduler was down. It also reads `running` / `queued` rows created by a cron fire or a retry (`get_inflight_scheduled_executions()`), which covers a lost record and the first boot after the change. Rows already `pending_retry` are left to `_recover_pending_retries()`. Runs started by other triggers are not picked up from the database.

### Statuses

| Status | Meaning |
|--------|---------|
| `pending_retry` | Failed, retry scheduled but not yet fired |
| Retry → `running` | Retry in progress |
| Retry → `success/failed` | Retry outcome |

### Database Operations

| Method | Purpose |
|--------|---------|
| `schedule_retry()` | Mark execution as pending_retry |
| `get_pending_retries()` | List executions awaiting retry |
| `clear_retry_scheduled()` | Clear after retry fires |
| `get_original_execution_id()` | Traverse chain for UI grouping |

---

## Database Operations

**Location**: `src/scheduler/database.py`

### Timestamp serialization contract (#1474)

The scheduler is a separate package that can't import `src/backend/utils/helpers.py`,
so it vendors a byte-parity mirror at **`src/scheduler/utils.py`** (regenerate from the
backend copy, like `failure_classifier.py`):

- **Writes** go through `utc_now_iso()` ("now") / `to_utc_iso(dt)` (caller datetimes) →
  always UTC with an explicit **`Z`** suffix. Every write site (`started_at`,
  `completed_at`, `last_run_at`, `next_run_at`, `retry_scheduled_at`, `validated_at` in
  `service.py`) emits `Z`. Previously they used
  `datetime.utcnow().isoformat()` (no `Z`), which JS `new Date(...)` mis-parsed as *local*
  time — schedule-triggered rows rendered shifted by the viewer's UTC offset.
- **Reads** go through `parse_scheduler_ts(s)` → **naive UTC**. It tolerates `…Z`, `…+03:00`,
  and legacy naive strings; an offset-bearing value is *converted then stripped* (instant
  preserved, model type stays naive). This is a **co-requisite of the write change** and
  lands in the same commit: once writes emit `Z`, `fromisoformat("…Z")` is tz-aware on 3.11+,
  and `update_execution_status`'s `datetime.utcnow() − started_at` would raise `aware − naive`.
- **Read-boundary siblings (backend):** historical naive rows are also normalized where the
  API leaked them raw — `db/schedules.py` `get_agent_executions_summary` /
  `get_fleet_executions` / `get_agent_schedules_summary` `last_run_at`, and `db/activities.py`
  `_row_to_activity` / `_mapping_to_activity` — via `parse_iso_timestamp`+`to_utc_iso`. The 5
  execution panels also parse via `parseUTC` (render-layer defense; covers WS-pushed values).
- **Caveat:** `agent_schedules.next_run_at` stays mixed-format across the scheduler (`Z`) and
  the backend's own `next_run_at.isoformat()` writers (aware offset) — safe because it is only
  parse-compared in Python, never lexicographically in SQL. See Architectural Invariant #16.

### Agent Schedule Read Operations

| Method | Line | SQL | Purpose |
|--------|------|-----|---------|
| `get_schedule(id)` | 114-120 | `SELECT * FROM agent_schedules WHERE id = ?` | Get single schedule |
| `list_all_enabled_schedules()` | 122-130 | `SELECT * FROM agent_schedules WHERE enabled = 1` | Load on startup |
| `list_all_schedules()` | 132-140 | `SELECT * FROM agent_schedules` | Sync detection (all states) |
| `list_agent_schedules(name)` | 142-150 | `SELECT * FROM agent_schedules WHERE agent_name = ?` | Per-agent list |
| `get_autonomy_enabled(name)` | 152-160 | `SELECT autonomy_enabled FROM agent_ownership` | Check autonomy |

### Agent Schedule Write Operations

| Method | Line | SQL | Purpose |
|--------|------|-----|---------|
| `update_schedule_run_times()` | 184-215 | `UPDATE agent_schedules SET last_run_at, next_run_at` (does NOT touch `updated_at` — Issue #420) | Track execution times |

### Agent Execution Operations

| Method | Line | SQL | Purpose |
|--------|------|-----|---------|
| `create_execution()` | 196-235 | `INSERT INTO schedule_executions` | Create execution record |
| `create_skipped_execution()` | 237-297 | `INSERT ... status='skipped'` | Record skipped execution (Issue #46) |
| `update_execution_status()` | 299-351 | `UPDATE schedule_executions SET status, response, ..., claude_session_id` | Complete execution (EXEC-023) |
| `get_execution(id)` | 353-359 | `SELECT * FROM schedule_executions WHERE id = ?` | Get execution |

---

## Service Method Reference

**Location**: `src/scheduler/service.py`

| Method | Line | Purpose |
|--------|------|---------|
| `__init__()` | 44-71 | Initialize service with DB, lock manager, Redis, snapshots |
| `initialize()` | 80-141 | Load schedules, detect missed, start APScheduler |
| `_get_missed_schedules()` | 142-194 | Detect schedules missed while container was down (Issue #145) |
| `shutdown()` | 196-207 | Stop APScheduler, close Redis, close lock manager |
| `fire_missed_schedules()` | 209-222 | Execute missed schedules on startup |
| `_get_job_id()` | 254-256 | Generate APScheduler job ID: `schedule_{id}` |
| `_parse_cron()` | 258-278 | Parse 5-field cron expression |
| `_add_job()` | 280-315 | Add agent schedule as APScheduler CronTrigger job |
| `_remove_job()` | 317-327 | Remove agent schedule job |
| `_get_next_run_time()` | 329-339 | Calculate next run time via croniter |
| `_sync_schedules()` | 345-360 | Top-level sync: calls agent sync + reminder reconcile |
| `_sync_agent_schedules()` | 362-424 | Sync agent schedule snapshot with DB |
| `_on_job_max_instances()` | 488-510 | APScheduler event handler for skipped jobs |
| `_record_skipped_agent_schedule()` | 512-550 | Record skipped agent execution |
| `_execute_schedule()` | 597-613 | Agent execution entry point (lock + delegate) |
| `_execute_schedule_with_lock()` | 615-758 | Agent execution with lock held |
| `_call_backend_execute_task()` | 760-833 | HTTP dispatch to backend + async handoff |
| `_poll_execution_completion()` | 835-887 | Poll DB for execution completion (SCHED-ASYNC-001) |
| `get_status()` | 1186-1212 | Get scheduler status |
| `is_healthy()` | 1214-1220 | Health check |

---

## Health & Status Endpoints

**Location**: `src/scheduler/main.py:76-134`

### GET /health

Returns 200 if scheduler is healthy, 503 otherwise.

```json
{"status": "healthy"}
```

### GET /status

Returns detailed scheduler status.

```json
{
  "running": true,
  "jobs_count": 5,
  "uptime_seconds": 3600.5,
  "last_check": "2026-01-13T10:30:00.000Z",
  "jobs": [
    {
      "id": "schedule_abc123",
      "name": "my-agent:Daily Report",
      "next_run": "2026-01-14T09:00:00+00:00"
    }
  ]
}
```

### GET /

Service information.

```json
{
  "service": "Trinity Scheduler",
  "version": "1.0.0",
  "endpoints": {
    "/health": "Health check",
    "/status": "Detailed status",
    "/api/schedules/{schedule_id}/trigger": "Manual trigger (POST)"
  }
}
```

---

## Docker Deployment

**Dockerfile** (`docker/scheduler/Dockerfile`):
```dockerfile
FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY docker/scheduler/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY src/scheduler /app/scheduler

ENV PYTHONPATH=/app
ENV PYTHONUNBUFFERED=1

HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:8001/health || exit 1

ENV DATABASE_PATH=/data/trinity.db
ENV REDIS_URL=redis://redis:6379
ENV HEALTH_PORT=8001
ENV LOG_LEVEL=INFO

CMD ["python", "-m", "scheduler.main"]
```

**Dependencies** (`docker/scheduler/requirements.txt`):
```
APScheduler>=3.10.0,<4.0.0
croniter>=2.0.1
httpx>=0.27.0
aiohttp>=3.9.0
redis>=5.0.0
pytz>=2024.1
pytest>=8.0.0
pytest-asyncio>=0.23.0
pytest-cov>=4.1.0
pytest-mock>=3.12.0
typing-extensions>=4.9.0
```

---

## Testing

**Location**: `tests/scheduler_tests/`

### Test Files

| File | Tests | Purpose |
|------|-------|---------|
| `test_config.py` | Configuration loading | Environment variables |
| `test_cron.py` | Cron expression parsing | 5-field format validation |
| `test_database.py` | Database operations | CRUD for schedules/executions |
| `test_locking.py` | Distributed locks | Redis lock acquire/release |
| `test_agent_client.py` | HTTP client | Agent communication |
| `test_service.py` | Scheduler service | Full integration tests |
| `test_async_dispatch.py` | Async dispatch + polling | SCHED-ASYNC-001 + dispatch-timeout error persistence (#1022): `_describe_exception()` branches, descriptive-raise on `ReadTimeout('')`, config-driven deadline, non-empty-error regression for both the main dispatch and the retry path (22 tests) |
| `conftest.py` | Fixtures | Mock database, Redis, models |

### Running Tests

```bash
# Run all scheduler tests
pytest tests/scheduler_tests/ -v

# Run with coverage
pytest tests/scheduler_tests/ --cov=src/scheduler --cov-report=html

# Run standalone test environment
docker compose -f docker/scheduler/docker-compose.test.yml up
```

---

## Error Handling

| Error Case | Handling | Result |
|------------|----------|--------|
| Schedule not found | Log error, return | Execution skipped |
| Schedule disabled | Log info, return | Execution skipped |
| Autonomy disabled | Log info, **advance next_run_at only** (no execution row, no last_run_at — #1472), return (cron only, not manual) | Skipped; projection stays fresh (no "Next: Nd ago") |
| **_add_job fails (bad cron/timezone)** | #1472: classify permanent (`UnknownTimeZoneError`/`ValueError`/`zoneinfo.ZoneInfoNotFoundError` → snapshot + log once, bounded) vs transient (retry next sync). API pre-validates (`services/schedule_validation.py`) so permanent failures rarely reach here. **#1823**: `ZoneInfoNotFoundError` — raised by APScheduler's `astimezone()` for a zone this runtime's IANA database lacks — is a `KeyError` subclass, so it used to fall through to the transient arm and retry every 60s forever. Added **by name**, never as a bare `KeyError`: this arm suppresses retries, so widening it would permanently park recoverable failures | Registered on retry, or bounded + surfaced (not a silent orphan) |
| Lock not acquired | Log info, return | Execution skipped (another running) |
| **Max instances reached** | Create skipped execution | **Recorded with status='skipped'** (Issue #46) |
| Agent not reachable | Update status=failed (with overwrite guard) | Error recorded |
| Agent timeout | Update status=failed (with overwrite guard) | Error recorded |
| Auth failure detected | Log auth-specific error | Error recorded with auth context |
| **TCP disconnect (SCHED-ASYNC-001)** | **Check DB before overwriting -- if backend already finalized, preserve status** | **No false failures** |
| **Dispatch timeout (#1022)** | Re-raised as a named non-blank error *before* the generic handler; outcome UNKNOWN (task may already be running → orphan) | Descriptive `error` persisted (never blank); cleanup service recovers any orphan |
| **Blank-stringifying exception (e.g. httpx timeout)** | `_describe_exception()` falls back to the exception type name | `error` never persisted blank (#1022) |
| **Polling deadline exceeded** | Raise exception, overwrite guard checks DB status | Error recorded (if genuinely stale) |
| Redis publish fails | Log error, continue | Execution still succeeds |

---

## Security Considerations

1. **Database Access**: Read-only access to schedules; write access only to executions
2. **Lock Tokens**: Random 16-byte hex tokens prevent lock hijacking
3. **Agent Communication**: Internal Docker network, no external exposure
4. **Internal API Auth**: Calls to backend `/api/internal/` endpoints include `X-Internal-Secret` header (C-003). Health endpoints remain unauthenticated (internal use only).
5. **Credential Isolation**: Scheduler has no access to agent credentials

---

## Graceful Shutdown

**Signal Handling** (`main.py:251-262`):
```python
def setup_signal_handlers(self, loop: asyncio.AbstractEventLoop):
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, lambda s=sig: asyncio.create_task(self._signal_handler(s)))

async def _signal_handler(self, sig):
    await self.shutdown()
```

**Shutdown Sequence** (`main.py:238-249`):
```python
async def shutdown(self):
    self._shutdown_event.set()
    if self.scheduler_service:
        self.scheduler_service.shutdown()
    if self.health_runner:
        await self.health_runner.cleanup()
```

---

## Trinity Connect Integration

The scheduler sends nothing to Trinity Connect itself (#4813). An external listener on `/ws/events` sees a scheduled run as the backend's `agent_activity` for the run's dispatch activity: see [Flow 4](#flow-4-live-signals). A skipped run has no live signal.

### Related Documentation

- **Trinity Connect**: [trinity-connect.md](trinity-connect.md) - Full feature flow for `/ws/events` endpoint

---

## Related Flows

- **Upstream**:
  - [scheduling.md](scheduling.md) - Backend CRUD for schedules (API layer)
  - [autonomy-mode.md](autonomy-mode.md) - Autonomy toggle affects execution
- **Downstream**:
  - [parallel-headless-execution.md](parallel-headless-execution.md) - Agent `/api/task` endpoint
  - [execution-log-viewer.md](execution-log-viewer.md) - Viewing execution transcripts
- **Related**:
  - [execution-queue.md](execution-queue.md) - Queue system (not used by scheduler)
  - [activity-stream.md](activity-stream.md) - Activity tracking (not yet integrated)
  - [trinity-connect.md](trinity-connect.md) - Filtered event broadcast for external listeners

---

## Migration Notes

**Embedded Scheduler Fully Removed (2026-02-11)**:

The embedded scheduler (`src/backend/services/scheduler_service.py`) has been completely removed. The dedicated scheduler is now the single source of truth for all schedule execution.

**Current Architecture**:
1. Backend only manages schedule CRUD in database
2. Dedicated scheduler syncs from database every 60 seconds
3. All triggers (cron and manual) are executed by dedicated scheduler
4. Activity tracking via internal API ensures Timeline visibility

---

## Revision History

| Date | Change |
|------|--------|
| 2026-11-27 | **Redis event publisher removed (#4813)**: the scheduler published `schedule_execution_*` events on a pub/sub channel that never had a subscriber, so they reached neither `/ws` nor `/ws/events`. `_publish_event`, its nine call sites and `PUBLISH_EVENTS` are gone. A run's live signal is the backend's `agent_activity` for its dispatch activity; a skipped run has none and is read from the executions API (Flow 4). |
| 2026-10-09 | **Process-schedule remnant removed (#3432)**: the scheduler no longer creates, reads or executes `process_schedules` / `process_schedule_executions` (nothing could create a row, and the execute route went with #430). Removed Flow 3 (renumbered 4–10 → 3–9), the process sync, the process events, the `process_schedule_` max-instances branch (such an id now falls to the unknown-prefix warning) and the process DB operations. The two tables are left in place on existing installs; no migration. |
| 2026-08-09 | **Legacy IANA timezone aliases (#1823)**: `python:3.13-slim` carries no codename pin, so both images silently migrated bookworm→trixie, where the IANA *backward-compatibility links* were split out of `tzdata` into `tzdata-legacy`. A schedule stored under any legacy alias (`Europe/Kiev`) then could not resolve. Three layers: (1) both images install `tzdata-legacy` + declare the `tzdata` wheel — `zoneinfo` reads the system db first and falls back to the wheel only for missing keys, so the wheel is the portability floor against the next silent base-tag move; guarded by `tests/unit/test_1823_tz_capability_parity.py`. (2) `validate_timezone` gains a `zoneinfo` probe (the resolver APScheduler's `astimezone()` actually binds; pytz bundles its own complete db and accepts every alias everywhere), and `validate_cron_expression` **delegates** to it — the create route calls only the latter and the update route only the former, so two probes meant two contracts. (3) `_add_job` files `ZoneInfoNotFoundError` in the **permanent** arm; as a `KeyError` subclass it previously fell through to transient and retry-stormed every 60s with a frozen `next_run_at` — the exact symptom #1472 existed to remove, and what canary **E-06** fires on. Also: a cron-only `PUT` now validates against the row's own timezone instead of a hardcoded `"UTC"` (deliberate 200→400 for an already-non-firing row), and the scheduler's `APScheduler` floor is pinned to the backend's `==3.11.0` so validator and executor cannot resolve different versions of the parser the contract is stated against. |
| 2026-07-06 | **UTC `Z`-suffix serialization (#1474)**: scheduler-written execution/schedule timestamps were naive (no `Z`), so JS `new Date(...)` parsed them as local time and schedule-triggered rows rendered shifted by the viewer's UTC offset. New vendored `src/scheduler/utils.py` (byte-parity mirror of backend `utils/helpers.py`): `utc_now_iso`/`to_utc_iso` writes emit `Z`; `parse_scheduler_ts` reads tolerantly and returns naive-UTC (write+read atomic — a `Z` write + a tz-aware read would break `update_execution_status`'s `aware − naive` duration math). Backend read boundaries (`get_agent_executions_summary`/`get_fleet_executions`/`get_agent_schedules_summary`; `db/activities.py` mappers) normalize historical naive rows; the 5 execution panels parse via `parseUTC`. `next_run_at` stays mixed-format across writers by design (Python-compared only). See the Timestamp serialization contract section + Architectural Invariant #16. |
| 2026-07-06 | **Stale `next_run_at` repair (#1472)**: fixed the "Next: Nd ago" bug across the projection-advance paths. Autonomy-off skip now advances `next_run_at` only (no row/last_run_at). Every fire outcome (success/dispatched/failure/exception) advances **once at fire time** (`_execute_schedule_with_lock`), replacing the per-branch advances — closes the failure/exception leak and a latent phantom-catch-up. `_add_job` returns a bool and classifies permanent (bad cron/tz — snapshot + log-once, bounded) vs transient (retried next sync) instead of orphaning silently; snapshot-on-success at all sync sites. `_get_missed_schedules` compares in UTC (was stripping tzinfo → non-UTC schedules mis-compared). New API validation `services/schedule_validation.py` matches the scheduler's 5-field/`CronTrigger`/`pytz` parser (was bare `croniter()` — accepted `@daily`/seconds-crons/quartz/bad-tz that then failed registration). UI `SchedulesPanel.vue` renders "Overdue by …"; canary **E-06** detects any residual. |
| 2026-06-14 | **Descriptive error on dispatch timeout (#1022)**: a dispatch `httpx.TimeoutException` is re-raised with a named, non-blank message (`"dispatch ... timed out after {N}s — outcome unknown"`) so the silent blank `error` (bare httpx timeouts `str()` to `''`) no longer lands. New `_describe_exception()` helper normalizes blank exceptions across all execution / retry / process-schedule error paths. Dispatch + pre-check HTTP deadlines lifted from literals to config: `DISPATCH_TIMEOUT` (default 30s) and `PRE_CHECK_TIMEOUT` (default 70s). Outcome of a dispatch timeout is UNKNOWN (backend may have already started the bg task → orphan recovered by cleanup). |
| 2026-05-09 | **MCP update_agent_schedule fixes (aaad4f6, #741/#742)**: (1) `src/mcp-server/src/tools/schedules.ts` — added explicit warning to `enabled` field description in `update_agent_schedule` so AI models do not inadvertently re-enable a disabled schedule when updating unrelated fields (e.g. cron expression). (2) `src/backend/routers/schedules.py` — added `max_retries` and `retry_delay_seconds` to `ScheduleUpdateRequest`; both were missing, so `exclude_unset=True` silently dropped them before they reached `db.update_schedule()`, making retry config uneditable via MCP. |
| 2026-04-23 | **Retry Default Flipped (#476)**: `max_retries` default `1 → 0`. Both new and existing schedules are opt-in now. Scheduled agents typically catch up on next tick; retries amplified load during multi-hour outages. |
| 2026-04-14 | **Automatic Retry (RETRY-001)**: Added Flow 10 documenting configurable retry mechanism for failed executions. New fields: max_retries, retry_delay_seconds, attempt_number, retry_of_execution_id, retry_scheduled_at. New status: pending_retry. |
| 2026-03-26 | **Line number refresh + Process Schedules documentation**: Updated all line numbers to match current code. Added Flow 3 (Process Schedule Execution), process schedule sync documentation, process schedule database operations, and full service method reference table. |
| 2026-03-13 | **Schedule Update Nullable Field Fix**: Changed `schedules.py:270` from `if v is not None` filter to `model_dump(exclude_unset=True)`. |
| 2026-03-11 | **Async Fire-and-Forget with DB Polling (SCHED-ASYNC-001, Issue #101)**: Replaced blocking HTTP call with async dispatch + DB polling. |
| 2026-03-09 | **Unified Execution via TaskExecutionService**: Scheduler now calls `POST /api/internal/execute-task` instead of agent containers directly. |
| 2026-03-02 | **MODEL-001 Model Selection**: `Schedule` has `model` field, passed to execution. |
| 2026-03-01 | **Skipped Execution Recording (Issue #46)**: APScheduler event listener for `EVENT_JOB_MAX_INSTANCES`. |
| 2026-02-21 | **Session ID Capture (EXEC-023)**: `claude_session_id` for "Continue as Chat" support. |
| 2026-02-20 | **Per-Schedule Execution Configuration**: Custom timeout and tool restrictions. |
| 2026-02-11 | **Scheduler Consolidation**: Removed embedded scheduler, manual triggers via dedicated scheduler. |
| 2026-02-05 | **Trinity Connect Integration**: Filtered broadcast for external event listeners. |
| 2026-01-29 | Added periodic schedule sync - new schedules work without restart |
| 2026-01-13 | Initial documentation - standalone scheduler service |

---

**Requirement Reference**: [DEDICATED_SCHEDULER_SERVICE.md](../../requirements/DEDICATED_SCHEDULER_SERVICE.md)
