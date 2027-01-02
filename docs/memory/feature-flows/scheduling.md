# Agent Scheduling Feature Flow

> Automated task execution for agents using cron-style scheduling

---

## Feature Overview

The Agent Scheduling feature enables users to automate agent tasks by configuring cron-based schedules. The **Dedicated Scheduler Service** (standalone container) executes scheduled tasks by sending messages to agents at specified times.

**Important**: All scheduled executions go through the [Execution Queue System](execution-queue.md) to prevent collisions with user chat or agent-to-agent calls.

**Architecture Change (2026-02-11):** The embedded scheduler (`src/backend/services/scheduler_service.py`) has been **completely removed**. Schedule execution is now handled exclusively by the [Dedicated Scheduler Service](scheduler-service.md).

**Key Capabilities:**
- Cron expression scheduling (5-field format)
- Timezone support (UTC, EST, PST, etc.)
- Execution history tracking
- Enable/disable individual schedules
- Manual trigger for testing (routed through dedicated scheduler)
- WebSocket real-time updates
- Queue-aware execution (429 on queue full)
- **Make Repeatable** - Create schedule from existing task execution (2026-01-12)
- **Configurable Timeout** - Per-schedule timeout (5m, 15m, 30m, 1h, 2h) (2026-02-20)
- **Tool Restrictions** - Per-schedule allowed tools list (null = all tools) (2026-02-20)
- **Run tier on every read** - each schedule says what access its runs get and why (`runs_as`, `runs_as_reason`, `created_by_you`, `created_by`), computed live from its creator; switching on a shared-person schedule on a Gemini/Codex agent is refused (#4281, see "Run Tier" below)

**Refactored (2025-12-31):**
- Access control via `AuthorizedAgent` dependency (not inline checks)
- Agent HTTP communication via `AgentClient` service (not raw httpx)

**Fixed (2025-01-02):**
- Scheduler now uses `AgentClient.task()` instead of `AgentClient.chat()` to ensure execution logs are stored in raw Claude Code `stream-json` format for proper display in the [Execution Log Viewer](execution-log-viewer.md)

---

## Architecture

> **Note (2026-02-11)**: Architecture updated to reflect scheduler consolidation. The embedded scheduler has been removed. All schedule execution is handled by the **Dedicated Scheduler Service**.

```
┌─────────────────────────────────────────────────────────────────────────┐
│                              Frontend                                    │
│  ┌─────────────────────────────────────────────────────────────────┐    │
│  │  AgentDetail.vue (Schedules Tab)                                 │    │
│  │  └── SchedulesPanel.vue                                          │    │
│  │      ├── Schedule List (enable/disable, trigger, edit, delete)   │    │
│  │      ├── Create/Edit Modal (cron presets, timezone)              │    │
│  │      └── Execution History (expandable; auto-polls every 10s    │    │
│  │          while a run is `running` — in place, never a re-flash,  │    │
│  │          per-schedule loading/error state, stale banner #1927)   │    │
│  └─────────────────────────────────────────────────────────────────┘    │
└─────────────────────────────────────────────────────────────────────────┘
                                    │
                                    ▼ HTTP/REST
┌─────────────────────────────────────────────────────────────────────────┐
│                              Backend                                     │
│  ┌─────────────────────────────────────────────────────────────────┐    │
│  │  routers/schedules.py                                            │    │
│  │  ├── CRUD endpoints (create, read, update, delete)               │    │
│  │  ├── Control endpoints (enable, disable, trigger)                │    │
│  │  └── Execution history endpoints                                 │    │
│  └─────────────────────────────────────────────────────────────────┘    │
│                                    │                                     │
│                 [CRUD only - no direct scheduler calls]                  │
│                                    │                                     │
│                                    ▼                                     │
│  ┌─────────────────────────────────────────────────────────────────┐    │
│  │  database.py (SQLite)                                            │    │
│  │  ├── agent_schedules: Schedule configurations                    │    │
│  │  └── schedule_executions: Execution history                      │    │
│  └─────────────────────────────────────────────────────────────────┘    │
└─────────────────────────────────────────────────────────────────────────┘
                                    │
    ┌───────────────────────────────┴───────────────────────────────┐
    │                                                               │
    ▼ [Syncs every 60s]                                             ▼ Manual Trigger
┌─────────────────────────────────────────────────────────────────────────┐
│                    Dedicated Scheduler Service                           │
│  ┌─────────────────────────────────────────────────────────────────┐    │
│  │  src/scheduler/service.py (APScheduler)                          │    │
│  │  ├── Load schedules from database on startup                     │    │
│  │  ├── Sync schedules from database every 60 seconds               │    │
│  │  ├── Execute: POST /api/internal/execute-task (backend)           │    │
│  │  ├── Backend handles: slot, activity, agent call, sanitize       │    │
│  │  └── Broadcast: WebSocket events for execution status            │    │
│  └─────────────────────────────────────────────────────────────────┘    │
└─────────────────────────────────────────────────────────────────────────┘
                                    │
                                    ▼ HTTP POST /api/internal/execute-task
┌─────────────────────────────────────────────────────────────────────────┐
│                    Backend (TaskExecutionService)                         │
│  ┌─────────────────────────────────────────────────────────────────┐    │
│  │  routers/internal.py → services/task_execution_service.py        │    │
│  │  ├── Acquire capacity slot                                       │    │
│  │  ├── Track activity (CHAT_START)                                 │    │
│  │  ├── POST to agent /api/task with retry                          │    │
│  │  ├── Sanitize credentials from response                          │    │
│  │  └── Release slot, complete activity                             │    │
│  └─────────────────────────────────────────────────────────────────┘    │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## Flow Details

### 1. Create Schedule Flow

**User Action:** Click "New Schedule" → Fill form (incl. model selector) → Click "Create"

> **Note (2026-02-11)**: Backend no longer calls scheduler directly. Schedules are created in the database, and the dedicated scheduler syncs automatically every 60 seconds.
> **Note (2026-03-02, MODEL-001)**: Form now includes a Model selector (`ModelSelector.vue`). The `model` field is stored in `agent_schedules` and forwarded to the agent when the schedule fires.

```
Frontend                          Backend                           Database
--------                          -------                           --------
SchedulesPanel.vue               schedules.py:85                 → db/schedules.py
POST /api/agents/{name}/          create_schedule()                 create_schedule()
schedules                         validate cron expression          INSERT agent_schedules
                                  ↓                                 (next_run_at calculated)
                                  db/schedules.py:99-168
                                  _calculate_next_run_at()
                                  Return 201 Created

                                                                    Dedicated Scheduler
                                                                    ------------------
                                                                    (within 60s sync interval)
                                                                    _sync_schedules()
                                                                    Detects new schedule
                                                                    APScheduler.add_job()
```

**Files:**
- `src/frontend/src/components/SchedulesPanel.vue` - Schedule creation form
- `src/backend/routers/schedules.py:85-113` - create_schedule endpoint
- `src/backend/db/schedules.py:99-168` - create_schedule() with next_run_at calculation
- `src/scheduler/service.py:224-316` - _sync_schedules() auto-detects new schedules

### 1a. Run Tier (#4281)

A schedule's runs are rated by its creator (`agent_schedules.owner_id`): an admin or the agent's owner gives owner-tier runs, anyone else a shared person's (no shell, no owner-added tools). A run a skill gate held keeps its schedule when it is approved and replayed, so the replay is rated the same way (trinity-enterprise#1437, [skill-gate.md](skill-gate.md) §3). Every read says which, computed live:

```
GET/POST/PUT /api/agents/{name}/schedules[/{id}]      routers/schedules.py
POST .../enable | .../disable                          _ScheduleView (once per request:
GET /api/ops/schedules (routers/ops.py)                  viewer tier, "you", RunTierLookups memo)
        |                                                       |
        v                                                       v
turn_tier_service.schedule_read_fields(lookups, agent, schedule, show_creator, viewer_id)
        -> schedule_run_tier(lookups, agent, schedule) -> RunTier(tier, kind, cause, creator_id)
             _schedule_tier  (the creator rule; turn_actor reads the same function)
             schedule_run_cause (total: a failed lookup -> "unknown", the tier stands)
        -> {runs_as, runs_as_reason{code,message}, created_by_you, created_by, created_by_has_access}
```

- `runs_as`: `owner` | `seat` (a seated creator, trinity-enterprise#1623) | `shared_person` | null (the tier lookup failed; never a guessed owner).
- Causes: `creator_owner_tier`, `no_recorded_creator` (owner); `creator_seated` (seat); `creator_not_owner_tier`, `seat_reach_off`, `creator_lost_access`, `creator_missing`, `agent_has_no_owner` (shared person); `unknown`. `creator_lost_access` and `creator_missing` do not run at all (below). An access read that fails leaves the cause as it would be without it.
- `created_by_has_access` (trinity-enterprise#1623): beside `created_by`, for a schedule the viewer did not create, whether that creator can still open the agent (`turn_tier_service.creator_lost_access`); null when not shown or not readable.
- `created_by` (display name, else username) only for viewer tier owner or key; a share holder, an agent key acting for one, or an agent key on an agent its owner does not own (trinity-enterprise#1844) gets `created_by_you` only.
- The fleet read preloads the memo with `db.get_agent_owners` + `db.get_users_by_ids` + `db.share_pairs` (three queries in all; the last fills the access rule for every creator × agent, trinity-enterprise#1623).
- Create (enabled), `POST .../enable` and a PUT that turns a disabled schedule on: on a Gemini/Codex agent, a shared-person rating is 409 `schedule_cannot_run_for_creator_on_runtime` (`_refuse_if_it_could_never_run`). On Claude Code it is allowed and the response says so. The runtime comes from `docker_utils.agent_runtime_async`, which falls back to Claude Code.
- The agent's hook reads the same answer at run time: `GET /api/agents/{name}/executions/{id}/turn-tier` adds `cause`, `schedule`, `creator`, `remedy` (`take_over` | `repair_agent_owner`) for a schedule-backed shared turn (`turn_tier_service.turn_tier_answer`).

#### Take-over (#4281)

The remedy for a creator-caused `shared_person` rating: the agent's owner or an admin becomes the creator.

```
POST /api/agents/{name}/schedules/{id}/take-over        routers/schedules.py::take_over_schedule
  dependencies=[require_person]  (agent/system/connector keys, loopback -> 403 person_required)
  name: OwnedAgent               (owner or admin; uniform 404 — also for an agent whose owner user row is gone)
  body ScheduleTakeOverRequest {expected_updated_at, reviewed{message, allowed_tools, model,
                                validation_enabled, validation_prompt}, delivery?, keep_delivery_to?}
        |
        v
services/schedule_take_over_service.take_over(db, agent, schedule, taker, body)
  taker already creator           -> no-op (200, no audit)
  schedule_run_tier == owner      -> 409 schedule_not_restricted
  delivery to someone else        -> clear | keep + echoed address, else 409 schedule_delivers_to_another_person
        |
        v
db.reassign_schedule_creator (db/schedules/crud.py)
  _take_over_snapshot -> compare owner_id, updated_at (as an instant), reviewed fields, delivery
  one UPDATE pinned to that snapshot (IS NOT DISTINCT FROM per column) AND NOT EXISTS
     an execution in queued/running/pending_retry
  SET owner_id=taker, webhook columns revoked (_webhook_revoked_values, shared with revoke_webhook_token),
      delivery NULL when cleared, updated_at=now
  rowcount 0 -> in_progress (409 schedule_run_in_progress) | changed (409 schedule_changed_since_review)
        |
        v
audit authorization/schedule_taken_over {schedule_id, previous_creator_id, new_creator_id,
                                         webhook_revoked, delivery_cleared}
-> ScheduleResponse (runs_as owner)
```

- **The former creator's in-flight writes**: `update_schedule` and `delete_schedule_with_outcome` add `owner_id = <caller>` for a non-admin (the owner's delete adds the creator it read instead, trinity-enterprise#1627); `generate_webhook_token(schedule_id, creator_id=)` adds it when the router allowed the caller at share tier (as creator). A write authorized just before the take-over gets rowcount 0 → 403.
- **`ScheduleResponse.can_take_over`** (`schedule_take_over_service.can_take_over`): a person at owner tier (`_ScheduleView.owner_tier_person`), not the creator, `runs_as == shared_person` with cause `creator_not_owner_tier`, `creator_missing`, `creator_lost_access` or `seat_reach_off` (the last two since trinity-enterprise#1623).
- **Run now**: a schedule whose creator can no longer open the agent → 409 `schedule_creator_lost_access` before anything else is checked or recorded, whoever calls (trinity-enterprise#1623; off the event loop). Then `trigger_schedule` calls `_refuse_key_run_of_a_shared_persons_schedule` — a non-person principal on a schedule not rated owner → 409 `schedule_runs_as_shared_person` before the scheduler hop; on a schedule whose creator is a seated person (rated owner with the kind `seat`, trinity-enterprise#1318) → 409 `schedule_runs_as_seated_person`, whose text offers no take-over. A person's manual run has the person's tier only from a reviewed version: when `turn_tier_service.run_now_lifts` (the caller's rating differs from the schedule's), the payload carries no `source_user_id`; if a person sent `expected_updated_at`, it is forwarded (UTC ISO) for the scheduler to compare (`_trigger_handler` 409 `schedule_changed_since_review`; `_execute_schedule_with_lock` fails the row on an edit before dispatch) with the caller as `reviewed_by_user_id`, which the scheduler records as the run's person only once the version matched (`reviewed_version: true` in its answer; without it `run_access` is `schedule`). When there is no lift and someone else created the schedule, the caller is `source_user_id` and the stored `updated_at` is forwarded as `expected_updated_at`, so the run is held to the version it was rated on. Without a reviewed version a lifted run is the schedule's own (`run_access: schedule`, the caller kept as `source_user_email` + key). Its retries are always rated as the schedule's own (`_rating_person`). MCP `trigger_agent_schedule` tells the 409s apart (`schedules.ts::triggerConflictDetail`): the scheduler's running lock (body exactly `{"detail": "Schedule is already executing"}`) → `already_running`; any other 409 → `refused` with the backend's `code` and `message` (test: `src/mcp-server/src/tools/schedules.trigger-conflict.test.ts`). The backend sends that lock detail only when the scheduler's 409 says `status: already_running` (`_scheduler_conflict_body`); any other scheduler 409 is relayed as `{code, message}`, `code` defaulting to `scheduler_conflict`. While the key's reads are narrowed to a person's, a triggered run is outside them (it records the key's owner and no link to the turn): the answer carries `X-Trinity-Read-Narrowed`, and the tool says that the run started, reads as not found for now and is not to be triggered again (tests: `tests/unit/test_agent_key_run_reads.py` section 9, `src/mcp-server/src/read-narrowing.test.ts`). **In flight, not just locked (#4892):** the scheduler lock covers only the dispatch (released once the backend accepts the run), so `_trigger_handler` also reads `get_inflight_execution_for_schedule` (`running`/`queued`, any `triggered_by`) under the lock and answers 409 `already_running` with that run's `execution_id`; the backend relays the id as `X-Execution-Id` (detail string unchanged) and in the 409 body beside the unchanged detail (`execution_id`, `message` naming the run), and the MCP tool returns it as `execution_id` (tests: `tests/unit/test_4892_schedule_trigger_dedup.py`). A run that died without ending holds triggers until the cleanup sweep fails it (agent timeout + `SLOT_TTL_BUFFER`; `queued` rows: backlog expiry, 24 h). A cron fire while a MANUAL run of the schedule is in flight records a `skipped` row naming that run and advances only `next_run_at` (`_execute_schedule_with_lock`); an earlier cron run in flight still overlaps as before (#132) (tests: `tests/unit/test_4892_stuck_run_and_cron_overlap.py`). Create and a real rename (trimmed, case-folded name changes) refuse a name another live schedule of the agent has — `_refuse_taken_schedule_name`, run off the event loop, 409 `schedule_name_taken`; an unchanged name is never checked, so pre-existing duplicates stay savable through the full form (`tests/unit/test_4892_schedule_name_taken_and_trigger_relay.py`).
- Tests: `tests/unit/test_4281_schedule_take_over.py`.

**A restricted run says so, and the operator is told once per creator:**

```
apply_result / pull apply_task_result      (task_execution_service.py, pull_coordination_service.py)
   -> schedule_tier_alerts.run_restriction(db, agent, execution)
        turn_tier_service.schedule_backed_run_tier -> RunTier   (None: not schedule-backed)
   -> turn_integrity.restricted_turn = {tier, kind, cause, schedule_id, creator_id, shell:false}
   -> (CAS won) schedule_tier_alerts.after_run -> sync(agent, creator_id)

create | PUT | enable | disable | delete    (routers/schedules.py, after the write)
admin pause | resume                        (routers/ops.py)
emergency stop                              (services/fleet_ops_service.py)
POST /api/internal/execute-task             (routers/internal.py, at_dispatch, off the loop)
   -> schedule_tier_alerts.sync(agent, creator_id)
        creator's LIVE enabled schedules on the agent, rated with schedule_run_tier
        any shared person -> platform_alerts.observe(agent, "schedule_runs_restricted", creator_id)
        none              -> platform_alerts.clear(...)
```

- One row per agent × creator: subject `schedule_runs_restricted:<creator id>`, id prefix `schedule-restricted-`, priority `medium`, 30-day net lifetime. Context: `cause`, `remedy`, `creator_id`, `schedule_ids` (≤20), `schedule_count`. The text names the creator (display name, else username), the cause, the remedy and up to 5 schedules.
- A person's ending is final for that cause (`person_ending_is_final`, material key `cause`); a new cause files again.
- The prefix is reserved, about-a-person and owner-only: the agent's owner tier sees it, a share holder and machine keys do not.
- A schedule that cannot be read mid-run (deleted) is stamped `schedule_unreadable` with no creator and files no row.
- Take-over calls `schedule_tier_alerts.sync` for the former and the new creator after its write.

#### On the Schedules tab (#4281)

```
AgentDetail.vue  <SchedulesPanel :owner-tier="!!agent.can_share">
SchedulesPanel.vue
  row: utils/scheduleRunTier.js::runTierView(schedule)    runs_as shared_person only (owner/null -> nothing)
       -> BaseBadge "Runs without shell" + runs_as_reason.message
       -> "Created by {created_by}" | "You created this schedule" (created_by_you) | none
       -> [Take over] when schedule.can_take_over === true
  Take over -> openTakeOver(schedule): a COPY of the read, so a refetch cannot change what is sent
       -> stores/schedules.js::fetchWebhookStatus   (live | none | failed, all said in the review)
       -> ScheduleTakeOverDialog.vue (BaseModal): full prompt, tools, model, validation + prompt,
          Workspace delivery (another person's -> clear (default) | keep), webhook, what changes
       -> confirm: utils/scheduleRunTier.js::takeOverBody(copy, {viewerEmail, delivery})
       -> stores/schedules.js::takeOver -> POST .../take-over (shared api client)
          200 -> close, reload list
          409/404 -> takeOverRefusalText(code) in the dialog; changed_since_review / not_restricted /
                 delivers_to_another_person (decided before the version, so a delivery added after
                 the open arrives as this code) / schedule_not_found reload the list and show the
                 current version (confirm disabled if nothing to adopt, or if the reload fails)
  Run now -> requestRun: warnsOnRunNow(schedule, ownerTier) (the read's run_now_lifts; shared_person when absent)
       no  -> POST .../trigger {} (no version)
       yes -> ScheduleRunNowDialog.vue (BaseModal) on a COPY: full prompt, tools, model, Workspace delivery,
              validation (on: "this run is not validated"), "this one run has your access",
              "retries have the schedule's own access"; focus on Cancel
           -> confirm: utils/scheduleRunTier.js::runNowBody(copy) = {expected_updated_at}
           -> POST .../trigger   200 -> close
              409 schedule_changed_since_review -> reviewAgain: confirm disabled, focus on Cancel;
                  reload, show the current version + runNowRefusalText; confirm stays disabled until
                  "I've reviewed this version" or the notice is closed (and for good if it is gone
                  or the reload failed)
       a coded 409 is shown as its message; only an uncoded 409 reads "already running"
  doesNotRun(schedule) (cause creator_lost_access | creator_missing, trinity-enterprise#1623):
       badge "Does not run", Run now disabled with DOES_NOT_RUN_TITLE; a 409
       schedule_creator_lost_access on a stale list shows its message and reloads
  seatNote(schedule): runs_as seat + created_by -> "Runs with {creator}'s seat access." (no badge)
  disable / delete of someone else's schedule: created_by_has_access === false -> the texts that
       promise no notice (trinity-enterprise#1627 dialogs otherwise)
  create dialog: !ownerTier -> the share-holder notice; a named refusal on save shows detail.message
  history row / execution modal: RestrictedRunMarker (badge / line) from exec.turn_integrity.restricted_turn
```

- `TasksPanel.vue` rows and `ExecutionDetail.vue` carry the same marker (`task-run-restricted`, `execution-restricted-line`).
- Tests: `src/frontend/tests/unit/scheduleRunTier4281.spec.js`, `schedulesPanelRunTier4281.mount.spec.js`, `scheduleRunNowReviewAgain.mount.spec.js`, `restrictedRunMarker4281.mount.spec.js`, `scheduleSeat1623.mount.spec.js`; backend `tests/unit/test_schedule_run_now_version.py`, `test_schedule_retry_rating.py`, `test_schedule_run_now_validation.py`.

#### A seated person's schedules, and a creator who lost access (trinity-enterprise#1623)

```
POST /api/agents/{name}/schedules   (the agent's key, X-Trinity-Execution-Id = a seated turn)
  dependencies.get_current_user -> _enforce_standing_work_fence
     route_tier_service.refused_in_restricted_turn -> "standing_work"
     the path's agent is the key's own (a sibling keeps the 403)
     route_tier_service.records_seat_turn_person   (row flag seat_turn_records_person; create only)
     turn_tier_service.seat_turn_schedule_person(db, principal) -> P | None
        the named turn is RUNNING and rates (owner, seat, P); every running turn that
        restricts standing work is P's own seated turn (the owner's own may run beside it)
     P -> principal._seat_turn_person = P, admitted | None -> the 403 as before
  create_schedule -> _schedule_creator(current_user): P's account (gone/suspended -> 403)
     delivery checks as P (the key may address only its owner, P may not -> no Workspace delivery)
     db.create_schedule(name, P.username, ...) -> sync_for(name, schedule)

PUT /api/agents/{name}/guardrails  (primary_reach in the body, after the write committed)
  -> schedule_tier_alerts.sync_agent(name)  (off the loop): sync for every creator on the agent
       seat reach off -> a seated creator's row, cause seat_reach_off; on -> cleared

POST /api/internal/execute-task   (every schedule run: timer, Run now, webhook, retry)
  -> schedule_tier_alerts.lost_creator_refusal(agent, execution_id)   (off the loop)
       turn_tier_service.schedule_of_run (whoever started it) + creator_lost_access
       True -> sync(agent, creator) [row cause creator_lost_access], run row FAILED,
               idempotency fail, 422 {error: schedule_creator_lost_access, message, execution_id}
       False | None (no creator, the owner, an active admin, a read that failed) -> dispatch as before
       (a suspended creator who does not own the agent rates as a shared person: _schedule_tier)

schedule_stop_notice._notify: _creator_can_open false (or unreadable) -> no notification, no mail
```

- Tests: `tests/unit/test_ent1623_seat_schedules.py`; the seated-turn cases in `test_ent1318_seat_reach.py` and `test_ent1624_visitor_shell_default.py`.

### 1b. Make Repeatable Flow (Create Schedule from Task)

**User Action:** Click calendar icon on completed task in Tasks tab → Fill remaining form fields → Click "Create"

```
Frontend                          Frontend                          Frontend
--------                          --------                          --------
TasksPanel.vue:251-261           AgentDetail.vue:583-594           SchedulesPanel.vue:790-802
User clicks calendar icon        handleCreateSchedule()            watch(initialMessage)
makeRepeatable(task)             - Set schedulePrefillMessage      - Detect new message
emit('create-schedule', msg)     - Switch to 'schedules' tab       - Pre-fill formData.message
                                                                   - Open create form modal
```

**Data Flow:**
1. User clicks calendar icon on a task row in TasksPanel.vue
2. `makeRepeatable(task)` emits `create-schedule` event with `task.message`
3. AgentDetail.vue `handleCreateSchedule(message)` handler:
   - Sets `schedulePrefillMessage` ref to the message
   - Switches `activeTab` to `'schedules'`
   - Clears prefill after 100ms delay (allows reuse)
4. SchedulesPanel.vue receives `initialMessage` prop
5. Watch on `initialMessage` (with `immediate: true`) fires:
   - Pre-fills `formData.message` with the task message
   - Resets other form fields (name, cron_expression, description, timezone)
   - Opens create form (`showCreateForm = true`)
6. User fills in schedule name, cron expression, and submits (uses same Create Schedule Flow above)

**Files:**
- `src/frontend/src/components/TasksPanel.vue:251-261` - Calendar button in action row
- `src/frontend/src/components/TasksPanel.vue:451` - `defineEmits(['create-schedule'])`
- `src/frontend/src/components/TasksPanel.vue:654-657` - `makeRepeatable(task)` function
- `src/frontend/src/views/AgentDetail.vue:84` - `@create-schedule="handleCreateSchedule"` event binding
- `src/frontend/src/views/AgentDetail.vue:148` - `:initial-message="schedulePrefillMessage"` prop
- `src/frontend/src/views/AgentDetail.vue:261` - `schedulePrefillMessage` ref
- `src/frontend/src/views/AgentDetail.vue:583-594` - `handleCreateSchedule(message)` handler
- `src/frontend/src/components/SchedulesPanel.vue:487-490` - `initialMessage` prop definition
- `src/frontend/src/components/SchedulesPanel.vue:790-802` - Watch handler for `initialMessage`

### 1c. Template-Declared Schedules at Creation (trinity-enterprise#89)

**Trigger:** an agent is created from a template whose `template.yaml` declares
a `schedules:` block. No user action — this is the fourth schedule producer,
alongside the router, MCP, and manifest deploy.

```
_resolve_template (crud.py)                       _materialize_agent_files (crud.py)
---------------------------                       ---------------------------------
github: branch                                    if declared and not config.ephemeral:
  _read_source_template(                            try:
      repo, creation-resolved PAT, @ref)               reconcile_declared_schedules(
    → template_service                                     name, declared, owner)
      .fetch_template_metadata_result_for_create()   except: WARNING   ← non-fatal
      (cache-bypassed, loud on failure)                    ↓
    → normalize_declared_schedules()             seen = {s.name for s in
local: branch                                            db.list_agent_schedules(name)}
  normalize_declared_schedules(                  per entry not in seen:
      tr.template_data["schedules"])                db.create_schedule(name, owner,
    ↓                                                   ScheduleCreate(enabled=…))
tr.declared_schedules  (ONE normalized carrier)     falsy return → WARNING + failed++
```

**Why a dedicated carrier rather than `template_data`.** `template_data` holds
two different shapes: raw template YAML on the `local:` path and `{}` on the
`github:` path — that branch has never populated it, which is why #383's
`persistent_state` and #1169's `data_paths` are effectively `local:`-only. Its
truthiness also gates `_stage_config_files`' credential-file generation, so
merging the shapes would change credential generation for every GitHub agent.
`declared_schedules` is normalized, symmetric, and consumed by exactly one step.

**Non-fatality is the invariant.** Every step in `_materialize_agent_files` is
non-fatal by design, and this function runs inside creation's destructive
rollback fence — an escaping raise would roll back a successful creation over a
schedule. The `try/except` therefore wraps the **entire** call including the
`list_agent_schedules` read, and each entry additionally has its own guard so
one bad entry never costs the rest.

**`db.create_schedule` returns `None`; it does not raise** — on an unknown
user, on no agent access, and on the #1445 `is_agent_live` no-orphan gate. A
`try/except` alone catches none of those, so the return value is checked and a
falsy result is counted as *failed*. The summary INFO line reports
created / skipped-existing / failed from **actual outcomes**, never from
`len(declared)`.

**`enabled` is passed explicitly.** `ScheduleCreate.enabled` defaults to
`True`; omitting it would arm every undeclared schedule and invert AC #3. A
declared `enabled: true` **is** honored — safety rests on
`agent_ownership.autonomy_enabled`, which is `INTEGER DEFAULT 0` with no
`register_agent_owner()` parameter, so a newly created agent can never fire.
(Caveat: `set_autonomy_status` force-enables *every* schedule on the first
autonomy toggle, so per-schedule intent is erased there either way — that, not
the flag, is the real control.)

**Idempotency runs in three places** (AC #4), all required:
1. **Creation** — name-match read-then-skip. No recreate hook: recreate goes
   through `lifecycle.py`, and an eager re-materialize would resurrect
   schedules an operator deliberately deleted.
2. **Within the block** — the reader dedupes by name (first wins) and the
   materializer's seen-set catches it again.
3. **Manifest deploy** — `system_service.create_schedules` runs *after*
   `create_agent_internal`, making it the second producer for the same agent.
   It gained the same name-match skip; without it, a manifest declaring
   `daily-briefing` on a template that also declares it yields **two** rows
   (there is no `UNIQUE(agent_name, name)` index, and adding one is a
   dual-track schema change that would fail on installs already holding
   duplicates).

Ghost agents are skipped at the caller — schedules on an ephemeral agent are a
400 by ent#69 fleet hygiene, and a new caller must exclude ghosts itself.

The reader, its tolerance matrix, and the catalog surface are in
[template-processing.md](template-processing.md#declared-schedules-trinity-enterprise89).

**Files:**
- `src/backend/services/template_schedules.py` — the tolerant reader
- `src/backend/services/agent_service/crud.py` — `_read_source_template`
  (ent#14 S2 renamed it from `_declared_schedules_for_github` and widened its
  return to `(metadata, reason)`: the `fork_to_own` gate decides from this same
  read, so schedules are no longer its only consumer),
  `reconcile_declared_schedules`, `_materialize_agent_files`
- `src/backend/services/system_service.py` — `create_schedules` name-match guard
- `tests/unit/test_ent89_schedule_materialization.py`,
  `tests/unit/test_ent89_manifest_no_duplicate.py`

### 2. Schedule Execution Flow (Automatic)

**Trigger:** APScheduler cron trigger fires in **Dedicated Scheduler Service**

> **Note (2026-02-11)**: Execution now handled entirely by the dedicated scheduler service (`src/scheduler/`), not the backend. Activity tracking is done via internal API endpoints.

```
Dedicated Scheduler               Backend                              Agent
-------------------               -------                              -----
APScheduler fires
service.py:_execute_schedule()
  |
  v
Check autonomy_enabled
Check lock (Redis)
  |
  v
Create execution record
db.create_execution(
  model_used=schedule.model)
  |
  v
POST /api/internal/execute-task -> routers/internal.py
  {async_mode: true,               |
   execution_id: "...",             v
   timeout_seconds: ...}          Spawn background task
  |                               (asyncio.create_task)
  v                                |
Receive {"status": "accepted"}     v
  |                               TaskExecutionService.execute_task()
  v                                 ├── Acquire capacity slot
Poll DB every 10s                   ├── Track activity (CHAT_START)
(SCHED-ASYNC-001)                   ├── POST to agent /api/task -------> POST /api/task
  |                                 │                                    {model: "opus"}
  v                                 │                                    Claude Code exec
Status != "running"?                ├── Sanitize response
  |                                 ├── Update execution record
  v                                 ├── Complete activity
Update scheduler's                  └── Release slot (finally)
  execution record
  |
  v
Publish WebSocket event
Release lock
```

> **Architecture change (2026-03-09, EXEC-024)**: Scheduler no longer calls agent containers directly or tracks activities via separate internal API endpoints. Instead, it dispatches to `POST /api/internal/execute-task` with `async_mode=True`. The backend's `TaskExecutionService` handles the full lifecycle (slot management, activity tracking, agent HTTP call with retry, credential sanitization). The scheduler polls the DB for completion.

**Authentication** (Updated 2026-02-15):
Claude Code uses whatever authentication is available in the agent container:
1. **OAuth session** (Claude Pro/Max subscription): If user ran `/login` in web terminal, session stored in `~/.claude.json` is used
2. **API key**: If `ANTHROPIC_API_KEY` environment variable is set (platform key or user-injected)

This enables scheduled tasks to use Claude Max subscription billing instead of API billing. The mandatory `ANTHROPIC_API_KEY` check was removed from `execute_headless_task()` in `docker/base-image/agent_server/services/claude_code.py` to support this flow.

**Capacity Handling**: If the agent's slots are full (`max_parallel_tasks` reached), `TaskExecutionService` returns a failed result and the scheduler records the execution as failed.

**Files:**
- `src/scheduler/service.py:237-345` - _execute_schedule_with_lock() execution logic
- `src/scheduler/service.py:760+` - _call_backend_execute_task() dispatches to backend
- `src/scheduler/database.py:167-250` - create_execution(), update_execution_status()
- `src/backend/routers/internal.py:186-270` - POST /api/internal/execute-task endpoint
- `src/backend/services/task_execution_service.py` - TaskExecutionService (slot, activity, agent call, sanitization)

**Key Implementation Detail (SCHED-ASYNC-001):**
The scheduler uses async fire-and-forget dispatch: the HTTP call to the backend returns immediately with `{"status": "accepted"}`, and the scheduler polls the SQLite DB every `POLL_INTERVAL` seconds (default 10s) until the execution status changes from `"running"` to `"success"` or `"failed"`. This prevents TCP connection drops on long-running tasks.

### 3. Manual Trigger Flow

**User Action:** Click play button on schedule

> **Note (2026-02-11)**: Manual triggers are now routed through the dedicated scheduler service to ensure consistent activity tracking.

```
Frontend                          Backend                           Dedicated Scheduler
--------                          -------                           -------------------
SchedulesPanel.vue               schedules.py:trigger_schedule()   POST /api/schedules/{id}/trigger
POST .../trigger                  |
                                  v
                                  httpx.post(SCHEDULER_URL +        main.py:_trigger_handler()
                                    "/api/schedules/{id}/trigger")  |
                                  |                                 v
                                  v                                 Validate schedule exists
                                  Return 200 OK                     create_task(_execute_manual_trigger)
                                  {status: "triggered"}             Return immediately
                                                                    |
                                                                    v (background)
                                                                    _execute_manual_trigger()
                                                                    - acquire lock
                                                                    - _execute_schedule_with_lock()
                                                                    - track activity via internal API
                                                                    - send task to agent
                                                                    - complete activity
```

**Note**: Manual triggers now have full activity tracking with `related_execution_id` linkage (added 2026-01-11), matching the automatic schedule execution flow.

**Files:**
- `src/frontend/src/components/SchedulesPanel.vue` - triggerSchedule() method
- `src/backend/routers/schedules.py` - trigger_schedule endpoint (proxies to scheduler)
- `src/scheduler/main.py:_trigger_handler()` - Manual trigger endpoint in scheduler
- `src/scheduler/service.py:_execute_manual_trigger()` - Execution with activity tracking

### 4. Enable/Disable Flow

**User Action:** Toggle enable/disable button

> **Note (2026-02-11)**: Backend only updates the database. The dedicated scheduler syncs changes automatically within 60 seconds.

```
Frontend                          Backend                           Dedicated Scheduler
--------                          -------                           -------------------
SchedulesPanel.vue               schedules.py                      (within 60s)
toggleSchedule()                  enable_schedule()                 _sync_schedules()
 (owner tier, someone else's:     disable_schedule()                Detects enabled change
  "Disable this schedule?")       ↓                                 APScheduler add/remove job
switchSchedule()                  db.switch_schedule(id, on, actor_id=)
 owner tier: POST .../enable|disable  (CAS on enabled; next_run_at;
 share holder: PUT {enabled}           webhook off on another's disable,
                                       back on with any enable)
                                  ↓ changed
                                  _record_change(): audit row
                                  + schedule_stop_notice.tell_creator (after the response)
```

**Access Control:** `OwnedAgent` on `/enable` and `/disable` (owner or admin). The creator switches their own schedule through `PUT .../schedules/{id}` with `{enabled}`, which takes `AuthorizedAgent` and the same `switch_schedule` pinned to the creator (trinity-enterprise#1627).

**Stopping someone else's schedule (trinity-enterprise#1627):** a disable by anyone but the creator also stops its webhook (`webhook_enabled = 0`, token kept; the webhook route answers 403 "Webhook is disabled for this schedule"), a new URL made for it meanwhile stays off too (`generate_webhook_token`), and any enable restores it. On a schedule already off (a webhook-only schedule) the disable stops the webhook alone: `switch_schedule` compare-and-sets on `webhook_enabled`, answers `unchanged` with `webhook_stopped: true`, and the route records and tells as for any stop (`_switch_changed`); the panel offers it as **Turn off** in the webhook section, since the row's switch would enable the schedule (trinity-enterprise#1623). The edit form's save never does it: a PUT whose `enabled` matches the stored state changes nothing. A switch that changed the schedule writes `configuration/schedule_enabled|schedule_disabled`; a disable of someone else's tells the creator: a notification on the agent (category `schedule`, not broadcast) and, when this install's own mail provider can send, a mail to their account address. The Edit form sends `enabled` only when it was changed.

**Files:**
- `src/frontend/src/components/SchedulesPanel.vue` - toggleSchedule() / switchSchedule()
- `src/backend/routers/schedules.py` - enable/disable endpoints, `_record_change`
- `src/backend/db/schedules/crud.py` - switch_schedule() (set_schedule_enabled() wraps it)
- `src/backend/services/schedule_stop_notice.py` - the creator's notification and mail
- `src/scheduler/service.py:224-316` - _sync_schedules() detects enabled state changes

### 5. Delete Schedule Flow

**User Action:** Click delete → Confirm

> **Note (2026-02-11)**: Backend only deletes from database. The dedicated scheduler removes the job on next sync.

```
Frontend                          Backend                           Dedicated Scheduler
--------                          -------                           -------------------
SchedulesPanel.vue               schedules.py                      (within 60s)
DELETE .../schedules/{id}         delete_schedule()                 _sync_schedules()
 (owner tier, someone else's:     ↓                                 Detects deleted schedule
  "Delete this schedule?")        db.delete_schedule_with_outcome() APScheduler remove_job()
                                  (soft delete: sets deleted_at;
                                   run history kept)
                                  ↓ changed
                                  _record_change(): audit row + creator's notice
```

**Access Control:** `AuthorizedAgent` (uniform 404 for a creator who lost access), then the writer: the creator, an admin, or the agent's owner as a person (`as_agent_owner=_is_person(...)`, pinned to the creator it read and the caller's live ownership). An agent or connector key may not delete a schedule its owner did not create (403 `schedule_created_by_another_person`). An admin can restore a deleted schedule for a limited time (`POST /api/admin/soft-deleted/schedules/{id}/recover`).

**Files:**
- `src/frontend/src/components/SchedulesPanel.vue` - deleteSchedule() method
- `src/backend/routers/schedules.py` - delete_schedule endpoint
- `src/backend/db/schedules/crud.py` - delete_schedule_with_outcome(), the only schedule delete (the caller gets what the audit row and the notice need)
- `src/scheduler/service.py:224-316` - _sync_schedules() detects deleted schedules

### 6. View All Executions (Tasks Tab)

**User Action:** Click "Tasks" tab on AgentDetail.vue

> **PERF-001 (2026-02-21)**: List endpoint now returns `ExecutionSummary` objects that exclude large text fields (`response`, `error`, `tool_calls`, `execution_log`). Full details fetched on-demand when user expands a task row.

```
Frontend                          Backend                           Database
--------                          -------                           --------
TasksPanel.vue                   schedules.py:435              →    db/schedules.py:655
GET /api/agents/{name}/           get_agent_executions()            get_agent_executions_summary()
executions?limit=100              AuthorizedAgent dependency         SELECT (specific columns)
                                  ↓                                  FROM schedule_executions
                                  return ExecutionSummary[]          WHERE agent_name = ?
                                                                     ORDER BY started_at DESC
                                                                     (uses idx_executions_agent_started)
```

**Access Control:** Uses `AuthorizedAgent` dependency - `name: AuthorizedAgent` validates access automatically.

**Files:**
- `src/frontend/src/components/ExecutionsPanel.vue` - loadExecutions() method
- `src/backend/routers/schedules.py:283-290` - get_agent_executions endpoint with AuthorizedAgent
- `src/backend/database.py:1462-1492` - db.get_agent_executions()

**Frontend Computed Stats (calculated client-side):**
- `successRate` - % of executions with status="success"
- `totalCost` - Sum of all execution costs
- `avgDuration` - Average duration_ms of completed executions

---

## API Endpoints

| Method | Path | Description | File:Line | Access |
|--------|------|-------------|-----------|--------|
| GET | `/api/agents/{name}/schedules` | List schedules | schedules.py:78 | AuthorizedAgent |
| POST | `/api/agents/{name}/schedules` | Create schedule | schedules.py:85 | CurrentUser |
| GET | `/api/agents/{name}/schedules/{id}` | Get schedule | schedules.py:116 | AuthorizedAgent |
| PUT | `/api/agents/{name}/schedules/{id}` | Update schedule | schedules.py:132 | CurrentUser |
| DELETE | `/api/agents/{name}/schedules/{id}` | Delete schedule | schedules.py:174 | CurrentUser |
| POST | `/api/agents/{name}/schedules/{id}/enable` | Enable | schedules.py:200 | AuthorizedAgent |
| POST | `/api/agents/{name}/schedules/{id}/disable` | Disable | schedules.py:218 | AuthorizedAgent |
| POST | `/api/agents/{name}/schedules/{id}/trigger` | Manual trigger | schedules.py:236 | AuthorizedAgent |
| GET | `/api/agents/{name}/schedules/{id}/executions` | Execution history | schedules.py:265 | AuthorizedAgent |
| GET | `/api/agents/{name}/schedules/{id}/analytics` | Per-schedule analytics (#868) — counts, success rate, duration p50/p95/p99, cost total, tool-call top-5 by total duration, daily timeline; `?window_hours=` ∈ {24, 168, 720}, default 168 | schedules.py:255 | AuthorizedAgent |
| GET | `/api/agents/{name}/executions` | All agent executions (summary) | schedules.py:435 | AuthorizedAgent |
| GET | `/api/agents/{name}/executions/{id}` | Get specific execution (full) | schedules.py:462 | AuthorizedAgent |
| GET | `/api/agents/{name}/executions/{id}/log` | Get execution log | schedules.py:309 | AuthorizedAgent |
| GET | `/api/agents/scheduler/status` | Scheduler status (admin) | schedules.py:354 | Admin only |
| POST | `/api/agents/{name}/schedules/{id}/webhook` | Generate/rotate webhook token | schedules.py:694 | Person or `schedules.manage` holder, then AuthorizedAgent (trinity-enterprise#719) |
| GET | `/api/agents/{name}/schedules/{id}/webhook` | Get webhook status and URL | schedules.py:746 | Person or `schedules.manage` holder, then AuthorizedAgent (trinity-enterprise#719) |
| DELETE | `/api/agents/{name}/schedules/{id}/webhook` | Revoke webhook token | schedules.py:867 | Person or `schedules.manage` holder, then AuthorizedAgent (trinity-enterprise#719) |

### Access Control Pattern

Endpoints use FastAPI dependencies from `src/backend/dependencies.py`:

```python
# Type aliases used in schedules router
from dependencies import AuthorizedAgent, CurrentUser

# AuthorizedAgent dependency (schedules.py:78)
@router.get("/{name}/schedules")
async def list_agent_schedules(name: AuthorizedAgent):
    # name is validated and returned by get_authorized_agent()
    # Raises 403 if user cannot access agent
    ...

# CurrentUser dependency (schedules.py:85)
@router.post("/{name}/schedules")
async def create_schedule(
    name: str,
    schedule_data: ScheduleCreate,
    current_user: User = Depends(get_current_user)
):
    # Manual check via db.create_schedule() which validates access
    ...
```

**Dependency definitions** (`src/backend/dependencies.py:168-259`):

| Dependency | Purpose | Check |
|------------|---------|-------|
| `AuthorizedAgent` | Read access to agent | `db.can_user_access_agent()` |
| `OwnedAgent` | Owner access (delete, share) | `db.can_user_share_agent()` |
| `CurrentUser` | Authenticated user | JWT/MCP key validation |

---

## Webhook Triggers (WEBHOOK-001, #291)

Each schedule can optionally expose a public webhook URL. Calling the URL triggers the schedule exactly once — same execution path as a manual trigger but with `triggered_by="webhook"` in the execution record. No JWT or API key is required; the opaque token embedded in the URL is the credential.

See [webhook-triggers.md](webhook-triggers.md) for the complete vertical slice.

### Token Lifecycle

```
POST .../webhook  →  32-byte token stored in agent_schedules.webhook_token
                      webhook_enabled = 1
                      Returns full URL: {base}/api/webhooks/{token}

GET .../webhook   →  Returns current status (has_token, webhook_enabled, webhook_url)

DELETE .../webhook →  token = NULL, webhook_enabled = 0 — old URL returns 404 immediately
```

Calling `POST .../webhook` again rotates the token, instantly invalidating the previous URL.

### Public Trigger Endpoint

**File**: `src/backend/routers/webhooks.py` — router prefix `/api/webhooks`, **no JWT auth**

```
POST /api/webhooks/{webhook_token}
Optional body: {"context": "...", "metadata": {...}}
Returns: 202 Accepted
```

Flow: token format check → DB lookup via partial index → rate limit (10/60s, Redis, fail-open) → append context to message → forward to scheduler → audit log.

### Schema Additions (migration `agent_schedules_webhook`)

**File**: `src/backend/db/migrations.py:1631-1648`

```sql
ALTER TABLE agent_schedules ADD COLUMN webhook_token TEXT;          -- 43-char urlsafe token, nullable
ALTER TABLE agent_schedules ADD COLUMN webhook_enabled INTEGER DEFAULT 0;

-- O(1) lookup; partial so only non-NULL rows are indexed
CREATE UNIQUE INDEX idx_schedules_webhook_token
    ON agent_schedules(webhook_token)
    WHERE webhook_token IS NOT NULL;
```

### DB Methods

**File**: `src/backend/db/schedules.py:515-594`

| Method | Purpose |
|--------|---------|
| `generate_webhook_token(schedule_id)` | `secrets.token_urlsafe(32)` → UPDATE + set `webhook_enabled=1` |
| `get_schedule_by_webhook_token(token)` | O(1) SELECT via partial index |
| `revoke_webhook_token(schedule_id)` | NULL token, set `webhook_enabled=0` |
| `get_webhook_status(schedule_id)` | Returns `{webhook_token, webhook_enabled, has_token}` |

### Scheduler Integration

**File**: `src/scheduler/main.py:136-221`

`_trigger_handler` reads `triggered_by` from the JSON body. Accepts `"manual"` or `"webhook"`; defaults to `"manual"`. Passes value through to `_execute_schedule_with_lock`, which stamps it on the `schedule_executions` row. Execution flow is otherwise identical to a manual trigger.

### Security

- Token entropy: `secrets.token_urlsafe(32)` = 43 chars ≈ 256 bits
- Format guard: regex `^[A-Za-z0-9_\-]{20,60}$` before DB lookup (avoids injection)
- Rate limit: 10 calls / 60s per token; fail-open on Redis unavailability
- Prompt injection: caller `context` wrapped in labeled separator, capped at 4000 chars
- Audit: every trigger writes to `audit_log` with caller IP; token truncated to 8 chars in endpoint field

---

## Database Schema

### agent_schedules
**Location**: `src/backend/database.py:457-477`

```sql
CREATE TABLE agent_schedules (
    id TEXT PRIMARY KEY,
    agent_name TEXT NOT NULL,
    name TEXT NOT NULL,
    cron_expression TEXT NOT NULL,      -- "0 9 * * *" format
    message TEXT NOT NULL,               -- Task message to send
    enabled INTEGER DEFAULT 1,
    timezone TEXT DEFAULT 'UTC',
    description TEXT,
    owner_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_run_at TEXT,                    -- Last execution time
    next_run_at TEXT,                    -- Calculated next run
    timeout_seconds INTEGER DEFAULT 900, -- Execution timeout (default 15 min, max 2h)
    allowed_tools TEXT,                  -- JSON array of tool names, NULL = all tools allowed
    model TEXT,                          -- Model override (MODEL-001), NULL = agent default
    webhook_token TEXT,                  -- WEBHOOK-001: opaque 43-char urlsafe token, nullable
    webhook_enabled INTEGER DEFAULT 0,  -- WEBHOOK-001: 0 = disabled, 1 = active
    FOREIGN KEY (owner_id) REFERENCES users(id)
);
```

**New Fields (2026-02-20, 2026-03-02):**
| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `timeout_seconds` | INTEGER | 900 | Per-schedule execution timeout (5m-2h) |
| `allowed_tools` | TEXT | NULL | JSON array of allowed Claude Code tools, NULL = all tools |
| `model` | TEXT | NULL | Model override for this schedule (MODEL-001). NULL = agent default |

### schedule_executions
**Location**: `src/backend/database.py:273-295`

```sql
CREATE TABLE schedule_executions (
    id TEXT PRIMARY KEY,
    schedule_id TEXT NOT NULL,
    agent_name TEXT NOT NULL,
    status TEXT NOT NULL,                -- pending, running, success, failed
    started_at TEXT NOT NULL,            -- UTC timestamp with 'Z' suffix
    completed_at TEXT,                   -- UTC timestamp with 'Z' suffix
    duration_ms INTEGER,
    message TEXT NOT NULL,               -- The message that was sent
    response TEXT,                       -- Agent's response (truncated to 10KB)
    error TEXT,                          -- Error message if failed
    triggered_by TEXT NOT NULL,          -- "schedule" or "manual"
    -- Observability fields (added 2025-11-29)
    context_used INTEGER,                -- Tokens used in context window
    context_max INTEGER,                 -- Max context window size
    cost REAL,                           -- Execution cost in USD
    tool_calls TEXT,                     -- JSON array of tool calls
    execution_log TEXT,                  -- Full Claude Code execution transcript (JSON)
    model_used TEXT,                     -- Model used for this execution (MODEL-001)
    FOREIGN KEY (schedule_id) REFERENCES agent_schedules(id)
);
```

> **Timezone Note (2026-01-15)**: All timestamps (`started_at`, `completed_at`, `last_run_at`, `next_run_at`) are stored as UTC with 'Z' suffix. Backend uses `utc_now_iso()` from `utils/helpers.py`. See [Timezone Handling Guide](/docs/TIMEZONE_HANDLING.md).

---

## WebSocket Events

The scheduler sends no events of its own (#4813). It dispatches a run through `POST /api/internal/execute-task`, so the run's live signal is the backend's `agent_activity` for its dispatch activity, on both `/ws` and `/ws/events`. The same holds for a manual or webhook-triggered run; only `details.triggered_by` differs.

### Run started
**Source**: `activity_service.track_activity`, called by `TaskExecutionService` (`start_dispatch_activity`)

```json
{
  "type": "agent_activity",
  "agent_name": "agent-name",
  "activity_id": "9f1c…",
  "activity_type": "chat_start",
  "activity_state": "started",
  "details": {
    "execution_id": "def456",
    "triggered_by": "schedule"
  }
}
```

### Run ended
**Source**: `activity_service.complete_activity`, closing the same `activity_id`

```json
{
  "type": "agent_activity",
  "agent_name": "agent-name",
  "activity_id": "9f1c…",
  "activity_type": "chat_start",
  "activity_state": "completed",   // or "failed", "cancelled"
  "error": null                    // error message if failed
}
```

The end event does not repeat `execution_id` or `triggered_by`: match it to its start by `activity_id`.

One run normally sends exactly these two events; there are no updates in between. Two cases send more: a run re-delivered from the durable queue opens a new activity for each delivery attempt (one start and one end per attempt), and a late result can correct a provisional `failed` close, which sends a second end event (`completed`) for the same `activity_id`.

### Runs with no live signal

The events above belong to the run's dispatch activity, so a run that never reaches dispatch sends none:

- **Skipped.** A run a gate held back (the previous run still going, a sync freeze, the agent's pre-check, the readiness gate) is a `skipped` row the scheduler writes itself, and nothing broadcasts it. `GET /api/agents/{name}/executions` lists it with `status: "skipped"`; the reason is in `error` on `GET /api/agents/{name}/schedules/{schedule_id}/executions` and `GET /api/agents/{name}/executions/{execution_id}` (MCP: `get_schedule_executions` with a `schedule_id`).
- **Refused before dispatch.** When the backend's admission gate refuses a run (no free slot, an open circuit breaker, a spent ephemeral budget), the row is written `failed` before any activity opens.
- **Queued.** A run handed to the durable queue has no event until a worker claims it, and none at all if it is cancelled while still queued.

A listener waiting on a start or end event for one of these waits forever: read the run's row from the executions API instead.

---

## Cron Expression Format

5-field cron format: `minute hour day month day_of_week`

| Field | Values | Example |
|-------|--------|---------|
| Minute | 0-59 | `*/15` (every 15 min) |
| Hour | 0-23 | `9` (9 AM) |
| Day | 1-31 | `*` (every day) |
| Month | 1-12 | `*` (every month) |
| Day of Week | 0-6 (Sun=0) | `1` (Monday) |

**Common Presets:**
- `0 9 * * *` - Daily at 9 AM
- `0 9 * * 1` - Weekly on Monday at 9 AM
- `0 */6 * * *` - Every 6 hours
- `*/30 * * * *` - Every 30 minutes

### Client-side cron validation (#925)

The schedule form pre-validates the cron expression as the user types, and the list marks
stored-invalid rows — the backend 400 is no longer the first feedback (design-system p17).

- **Validator**: `src/frontend/src/utils/cronValidation.js` — a pure, zero-dependency mirror of
  the backend's exact grammar (`services/schedule_validation.py::validate_cron_expression`:
  5-field split + verbatim `_dow_to_apscheduler` port + APScheduler 3.11 field rules, including
  the prefix-matched name expressions, the step-span rule, and the Python-truthiness
  `last or MAX` fallback). Total + fail-open: an internal error returns `{valid: true}` so a
  port bug can never brick the panel; the server 400 stays the authority.
- **Form gating** (`SchedulesPanel.vue`): `shouldShowCronError` (pure, exported) — while
  creating, the inline error appears only after first blur and only for non-empty input; while
  editing, an invalid stored cron (incl. empty) shows unconditionally. The format-hint line is
  the reserved error slot (no modal jump). Submit is disabled only when the cron is
  **non-empty AND invalid** — empty keeps the native `required` bubble. Presets come from the
  exported `CRON_PRESETS` and are fixture-proven valid.
- **Row icon**: `computeCronValidityMap(schedules)` → warning triangle inside the cron chip for
  invalid rows, tooltip/aria-label exactly `Invalid cron expression`.
- **Drift alarm**: both suites assert the shared probe-generated fixture
  `tests/fixtures/cron-grammar-cases.json` — `tests/unit/test_925_cron_grammar_fixture.py`
  against the live backend validator (fires on an APScheduler grammar change),
  `src/frontend/tests/unit/cronValidation.spec.js` against the client mirror. Quirk rows
  (`MON/999`, `jan/0`, `lastx`, `0-6,1` vs `0-6`, falsy-zero `0-0/2`) are pinned verbatim and
  must not be "fixed" — parity outranks tidiness.

---

## Dependencies

**Python packages** (docker/backend/Dockerfile):
- `apscheduler==3.11.3` - Async job scheduler (3.11.1+ fixes the DST fall-back bug, #3940). `docker/scheduler/requirements.txt` pins the SAME version (#1823): the backend validates by constructing the `CronTrigger` the scheduler will register, so a floor on one side lets validator and executor resolve different parsers
- `croniter==5.0.1` - Cron expression parsing
- `pytz==2024.2` - Timezone support. **Not the authoritative resolver** — pytz bundles its own complete tz database, while APScheduler's `astimezone()` re-resolves the zone through the stdlib `zoneinfo` (#1823)
- `tzdata==2026.3` (+ the `tzdata-legacy` apt package) - The IANA database `zoneinfo` reads. `tzdata-legacy` carries the *backward-compatibility links* (`Europe/Kiev` → `Europe/Kyiv`), split out of `tzdata` in Debian trixie; without it every schedule stored under a legacy alias fails to register (#1823). Guarded by `tests/unit/test_1823_tz_capability_parity.py`
- `httpx` - Async HTTP client (used by `SchedulerService._call_backend_execute_task`)

---

## Agent HTTP Client Service

**Added**: 2025-12-31 (Plan 03 refactoring)

The dedicated scheduler does **not** talk to agent containers. Each fire goes through
`SchedulerService._call_backend_execute_task` (`src/scheduler/service.py`), which POSTs to the
backend's `/api/internal/execute-task` (`async_mode: true`, `Idempotency-Key: sched:{execution_id}`).
The backend's `TaskExecutionService` then POSTs the agent's `/api/task` (`agent_post_with_retry`
in `services/task_execution_service.py`). There is no `src/scheduler/agent_client.py`; it was removed in v0.7.0.

### Dispatch from the Dedicated Scheduler

**Location**: `src/scheduler/service.py`

```python
result = await self._call_backend_execute_task(
    agent_name=schedule.agent_name,
    message=effective_message,
    triggered_by=triggered_by,
    model=schedule.model,
    timeout_seconds=schedule.timeout_seconds,
    allowed_tools=schedule.allowed_tools,
    execution_id=execution.id,
    deliver_to_workspace_email=schedule.deliver_to_workspace_email,
)
# result is a dict: status 'dispatched' (async hand-off, completion polled from the DB),
# 'success', or a failure.
```

### AgentClient API

**Location**: `src/backend/services/agent_client.py`

| Method | Purpose | Timeout | Retry | Circuit Breaker |
|--------|---------|---------|-------|-----------------|
| `task(message)` | Execute stateless task (raw log format) | 900s (15 min) | No | Yes |
| `chat(message, stream)` | Send chat message (simplified log format) | 900s (15 min) | No | Yes |
| `get_session()` | Get context info | 5s | Yes (3x) | Yes |
| `health_check()` | Check agent health | 5s | Yes (3x) | Yes |

**Important**: The scheduler uses `task()` not `chat()`. The `task()` method calls `/api/task` which returns raw Claude Code `stream-json` format required by the log viewer. The `chat()` method calls `/api/chat` which returns a simplified format that is not compatible with `parseExecutionLog()`.

**Reliability (RELIABILITY-001, refined by #474)**: All calls go through a per-agent circuit breaker. After 3 consecutive `ConnectError`/`ConnectTimeout` failures (the `CIRCUIT_FAILURE_EXCEPTIONS` tuple in `services/agent_client.py`), the circuit opens and subsequent calls fail immediately with `AgentCircuitOpenError` (30s cooldown). Read/write timeouts, pool exhaustion, mid-write broken-pipe/reset, and garbled HTTP framing (the `TRANSIENT_TRANSPORT_EXCEPTIONS` tuple) still surface as `AgentNotReachableError` but do **not** count toward the threshold — those are client-side / mid-request noise, not agent unhealth. Only idempotent calls (`health_check`, `get_session`) have automatic retries (3 attempts, exponential backoff). `task()` and `chat()` are NOT retried to prevent double-execution. Connection pooling reuses persistent `httpx.AsyncClient` instances per agent.

### Response Models

**AgentChatResponse** (`agent_client.py:138-142`):
```python
@dataclass
class AgentChatResponse:
    response_text: str           # Agent's text response (truncated to 10KB)
    metrics: AgentChatMetrics    # Parsed observability data
    raw_response: Dict[str, Any] # Original JSON from agent
```

**AgentChatMetrics** (`agent_client.py:127-134`):
```python
@dataclass
class AgentChatMetrics:
    context_used: int            # Tokens in context window
    context_max: int             # Max context window size
    context_percent: float       # Usage percentage
    cost_usd: Optional[float]    # Execution cost
    tool_calls_json: Optional[str]      # JSON array of tool calls
    execution_log_json: Optional[str]   # Full execution transcript
```

### Error Handling

**Exceptions** (`agent_client.py:158-177`):

| Exception | Meaning | HTTP Equivalent |
|-----------|---------|-----------------|
| `AgentNotReachableError` | Connection failed or timeout | 503 Service Unavailable |
| `AgentCircuitOpenError` | Circuit breaker open (agent known unhealthy) | 503 fast-fail |
| `AgentRequestError` | Agent returned error status | 4xx/5xx from agent |
| `AgentClientError` | Base exception | General failure |

**Scheduler error handling**: the agent-client exceptions above are raised inside the backend,
not the scheduler. `_call_backend_execute_task` raises a plain `Exception` when the backend
returns a non-200 or the dispatch deadline passes (the message names the threshold, and the
outcome is unknown). The caller records the fire as failed, unless the backend has already
finalized that execution (the SCHED-ASYNC-001 anti-overwrite guard).

---

## Related Files

> **Note (2026-02-11)**: The embedded scheduler (`src/backend/services/scheduler_service.py`) has been **removed**. Schedule execution is now handled by the dedicated scheduler service.

| Category | File | Purpose |
|----------|------|---------|
| **Scheduler** | `src/scheduler/service.py` | APScheduler service (execution, sync) |
| **Scheduler** | `src/scheduler/main.py` | Service entry point, health endpoints, manual trigger |
| **Scheduler** | `src/scheduler/database.py` | Schedule/execution DB operations |
| **Scheduler** | `src/scheduler/locking.py` | Redis distributed locks |
| Backend | `src/backend/routers/schedules.py` | REST API endpoints (CRUD, proxies trigger) |
| Backend | `src/backend/routers/internal.py` | Internal API for activity tracking |
| Backend | `src/backend/db/schedules.py` | Schedule DB operations with next_run_at calculation |
| Backend | `src/backend/dependencies.py` | Access control dependencies |
| Frontend | `src/frontend/src/components/SchedulesPanel.vue` | Schedule management UI |
| Frontend | `src/frontend/src/components/ExecutionsPanel.vue` | Execution history UI |
| Frontend | `src/frontend/src/components/SchedulesPanel.vue` | Per-schedule execution history (expand → `loadExecutions(id)`; 10s poll while a run is `running`). #1927: `executions[id]` is assigned only on success (`undefined` = never loaded, `[]` = loaded-empty), `executionsLoading`/`executionsError`/`executionsLoadedAt` are keyed by schedule id, the chain is `viewState(...)` (loading only with no data; `LoadFailed dense` on a failed first fetch — never "No executions yet"; sibling `InlineError` stale banner on a failed poll with rows on screen); the `agentName` watcher resets this state and stops the poll |
| Frontend | `src/frontend/src/views/AgentDetail.vue` | Tab integration |
| Docker | `docker/scheduler/Dockerfile` | Scheduler container |

---

## Execution Observability

Each execution now tracks detailed observability data extracted from the agent's response:

### Fields Captured

| Field | Type | Source | Description |
|-------|------|--------|-------------|
| `context_used` | INTEGER | session.context_tokens | Tokens used in context window |
| `context_max` | INTEGER | session.context_window | Maximum context window size |
| `cost` | REAL | metadata.cost_usd | Cost in USD for this execution |
| `tool_calls` | TEXT | execution_log (JSON) | Array of tool calls made |

### UI Features

1. **Progress Bar**: Visual context usage indicator (green < 50%, yellow < 75%, orange < 90%, red >= 90%)
2. **Cost Display**: Formatted as `$0.0123` in execution rows
3. **Execution Detail Modal**: Click any execution to see full details:
   - Message sent
   - Response received
   - Tool calls with duration and success status
   - Error details if failed
4. **Executions Tab**: Dedicated tab on AgentDetail.vue showing:
   - All executions across all schedules
   - Summary stats (total, success rate, total cost, avg duration)
   - Sortable table view with full observability data

---

## Scheduler Service Implementation

> **Note (2026-02-11)**: This section documents the **Dedicated Scheduler Service** (`src/scheduler/`), not the removed embedded scheduler.

For complete scheduler service documentation, see [scheduler-service.md](scheduler-service.md).

### Key Implementation Details

**Initialization** (`src/scheduler/service.py:71-98`):
- Creates APScheduler with MemoryJobStore
- Loads all enabled schedules from database on startup
- Builds snapshot for change detection during sync

**Periodic Sync** (`src/scheduler/service.py:224-316`):
- Every 60 seconds, compares database state with in-memory jobs
- Detects new, deleted, and updated schedules
- Adds/removes APScheduler jobs accordingly

**Cron Parsing** (`src/scheduler/service.py:100-120`):
```python
def _parse_cron(self, cron_expression: str) -> Dict:
    """
    Parse a cron expression into APScheduler CronTrigger kwargs.

    Format: minute hour day month day_of_week
    Examples:
      - "0 9 * * *" = Every day at 9:00 AM
      - "*/15 * * * *" = Every 15 minutes
      - "0 0 * * 0" = Every Sunday at midnight
    """
    parts = cron_expression.strip().split()
    if len(parts) != 5:
        raise ValueError(f"Invalid cron expression: {cron_expression}. Expected 5 parts.")

    return {
        'minute': parts[0],
        'hour': parts[1],
        'day': parts[2],
        'month': parts[3],
        'day_of_week': parts[4]
    }
```

---

## Activity Stream Integration (NEW: Req 9.7)

**Implemented**: 2025-12-02
**Updated**: 2026-01-11 - `related_execution_id` now a top-level field for structured SQL queries
**Updated**: 2026-02-11 - Activity tracking moved to internal API for dedicated scheduler
**Updated**: 2026-10-09 - Activity rows are created and closed in-process by `TaskExecutionService` on `execute-task`; internal activity endpoints removed (#3434)

Schedule executions now create persistent activity records in the unified activity stream for cross-platform observability. Activity rows are written in-process by `TaskExecutionService` for each run the scheduler dispatches via `POST /api/internal/execute-task`.

### Activity Tracking Flow

The dedicated scheduler makes no activity-tracking calls of its own (the former `POST /api/internal/activities/track` and `/complete` endpoints had no callers and were removed in #3434):

1. The scheduler dispatches each run with `POST /api/internal/execute-task` (`X-Internal-Secret` auth), carrying `triggered_by="schedule"` (cron) or `"manual"` plus the `execution_id`.
2. `TaskExecutionService.execute_task()` creates the activity row in-process via `activity_service.track_activity()` (`activity_type=chat_start`, `related_execution_id=execution_id`).
3. The same service completes it in-process via `activity_service.complete_activity()` when the run reaches a terminal state.

### Database Records

Each schedule execution creates:
1. **schedule_executions** record (existing): Full execution details, response, error, cost, tool_calls
   - ID format: `token_urlsafe(16)` - permanent, used for API and UI navigation
2. **agent_activities** record (NEW): Unified activity stream with:
   - `activity_type`: "chat_start" with `triggered_by` = "schedule" / "manual" (written by `TaskExecutionService`; historical rows may carry "schedule_start")
   - `related_execution_id`: Links to `schedule_executions.id` - enables structured SQL queries
   - `duration_ms`: Calculated on completion
   - Parent-child relationships with tool calls (future)

**Activity Linkage Pattern** (2026-01-11):
```sql
-- Find all activities for a given execution
SELECT * FROM agent_activities
WHERE related_execution_id = ?
ORDER BY started_at;

-- Join activities with execution details
SELECT a.*, e.status, e.cost, e.duration_ms
FROM agent_activities a
JOIN schedule_executions e ON a.related_execution_id = e.id
WHERE e.agent_name = ?;
```

### Activity Events

The activity record above is what clients receive live: its opening and its close are the two `agent_activity` events shown under [WebSocket Events](#websocket-events). There is no separate schedule event.

### Query Examples

**Get recent schedule activities** (the per-agent `GET /api/agents/{name}/activities` was removed in #3434):
```bash
sqlite3 ~/trinity-data/trinity.db "SELECT * FROM agent_activities WHERE agent_name='my-agent' AND triggered_by IN ('schedule','manual') ORDER BY started_at DESC LIMIT 20"
```

**Get schedule activity with execution details**:
```sql
SELECT a.*, se.response, se.error, se.cost, se.tool_calls
FROM agent_activities a
JOIN schedule_executions se ON a.related_execution_id = se.id
WHERE a.activity_type = 'chat_start'
  AND a.triggered_by = 'schedule'
  AND a.agent_name = 'my-agent'
ORDER BY a.started_at DESC
```

**Cross-agent run timeline** (scheduled runs are the rows whose `triggered_by` is `schedule`):
```bash
curl "http://localhost:8000/api/activities/timeline?activity_types=chat_start&start_time=2025-12-02T00:00:00"
```

### Benefits

- Unified observability across chat and schedules
- Parent-child relationships (future: tool calls within schedules)
- Cross-agent timeline queries
- Real-time WebSocket monitoring
- Full audit trail with user attribution

See: `activity-stream.md` for complete details

---

## MCP Integration (Added 2026-01-29)

Schedule management is now available via MCP tools, enabling programmatic control from Claude Code or other MCP clients.

### Available MCP Tools

| Tool | Description |
|------|-------------|
| `list_agent_schedules` | List all schedules for an agent |
| `create_agent_schedule` | Create a new cron-based schedule |
| `get_agent_schedule` | Get schedule details |
| `update_agent_schedule` | Update schedule configuration |
| `delete_agent_schedule` | Delete a schedule |
| `toggle_agent_schedule` | Enable/disable a schedule |
| `trigger_agent_schedule` | Manually trigger execution |
| `get_schedule_executions` | Get execution history |

### MCP Tool Parameters

Both `create_agent_schedule` and `update_agent_schedule` support the full schedule configuration:

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `timeout_seconds` | number | 900 | Execution timeout in seconds |
| `allowed_tools` | string[] | null (all) | Restrict tools available during execution |
| `model` | string | null (agent default) | Model override for executions |

**Files**: `src/mcp-server/src/tools/schedules.ts` (Zod schemas), `src/mcp-server/src/types.ts` (TypeScript interfaces)

### Example: Orchestrator Creating Worker Schedule

```javascript
// Head agent (Claude Code) creating a schedule on a worker
await mcp.call("create_agent_schedule", {
  agent_name: "report-generator",
  name: "Daily Sales Report",
  cron_expression: "0 9 * * 1-5",  // Weekdays at 9am
  message: "Generate the daily sales report and email to team",
  timezone: "America/New_York",
  enabled: true,
  timeout_seconds: 1800,                       // 30 min timeout
  allowed_tools: ["Read", "Glob", "Grep", "WebFetch"],  // Read-only + web
  model: "claude-sonnet-4-6"                    // Use Sonnet for cost efficiency
});
```

### Access Control

| Key Scope | Own Schedules | Other Agents' Schedules |
|-----------|---------------|-------------------------|
| User | Full CRUD | Full CRUD (if agent owner) |
| Agent | Full CRUD | Read/toggle/trigger only (if permitted) |
| System | Full CRUD | Full CRUD (all agents) |

See `mcp-orchestration.md` for full MCP authentication and access control details.

---

## Known Issues

None currently. Previous issues have been resolved.

### FIXED: New schedules don't execute until scheduler restart

**Fixed**: 2026-01-29

**Original Symptoms**:
- `next_run_at` field was `None` for newly created schedules
- Schedule never executed until scheduler container was restarted
- Timeline markers didn't show (they depend on `next_run_at`)

**Root Cause**: The backend created schedules without calculating `next_run_at`, and the dedicated scheduler only loaded schedules on startup with no sync mechanism.

**Solution** (two parts):

1. **Calculate `next_run_at` in database layer** (`src/backend/db/schedules.py`):
   - `create_schedule()` now calculates `next_run_at` using croniter before INSERT
   - `update_schedule()` recalculates when cron_expression, timezone, or enabled status changes
   - `set_schedule_enabled()` recalculates when enabling, clears when disabling

2. **Periodic schedule sync in dedicated scheduler** (`src/scheduler/service.py`):
   - Added `_sync_schedules()` method that compares database state with in-memory APScheduler jobs
   - Detects new, updated, and deleted schedules
   - Called every 60 seconds (configurable via `SCHEDULE_RELOAD_INTERVAL` env var)
   - Automatically adds/removes/updates jobs without restart

**Data Flow (Fixed)**:
```
API Request                  Backend                    Scheduler Container
-----------                  -------                    -------------------
POST /schedules  ------>  db/schedules.py:create_schedule()
                          - Calculate next_run_at via croniter
                          - INSERT with next_run_at populated
                          - Return 201 Created

                                                        (within 60s sync interval)
                                                        service.py:_sync_schedules()
                                                        - Detect new schedule
                                                        - Add APScheduler job
                                                        - Log: "Adding new schedule X"
```

**Related Files**:
- `src/backend/db/schedules.py:26-50` - `_calculate_next_run_at()` helper
- `src/backend/db/schedules.py:99-168` - `create_schedule()` with next_run_at
- `src/backend/db/schedules.py:199-261` - `update_schedule()` with recalculation
- `src/backend/db/schedules.py:290-315` - `set_schedule_enabled()` with recalculation
- `src/scheduler/service.py:224-316` - `_sync_schedules()` and `_sync_agent_schedules()`
- `src/scheduler/config.py:46-48` - `schedule_reload_interval` setting

---

## Status
**Updated 2026-08-09** - **Legacy IANA timezone aliases (#1823)**: a valid `timezone` is one BOTH resolvers accept, not "a pytz zone". `validate_timezone` now probes `zoneinfo` (what APScheduler's `astimezone()` binds through) and `validate_cron_expression` delegates to it, so the create route (which calls only the latter) and the update route (only the former) share one contract; a cron-only `PUT` validates against the row's stored timezone rather than a hardcoded `"UTC"`. Aliases are supported, not normalized — the images now ship `tzdata-legacy` + the `tzdata` wheel. See the Dependencies section and `docs/memory/feature-flows/scheduler-service.md` for the `_add_job` permanent/transient half.

**Updated 2026-03-09** - **MCP Tool Parity (#85)**: Added `timeout_seconds`, `allowed_tools`, and `model` parameters to MCP `create_agent_schedule` and `update_agent_schedule` tools. TypeScript interfaces updated in `src/mcp-server/src/types.ts`, Zod schemas updated in `src/mcp-server/src/tools/schedules.ts`.
**Updated 2026-03-02** - **MODEL-001 Model Selection**: Per-schedule model override. New `model` column on `agent_schedules`, `model_used` column on `schedule_executions`. ModelSelector.vue component in create/edit form. Model forwarded through scheduler service to agent container. model_used recorded on every execution for audit. See [model-selection.md](model-selection.md).
**Updated 2026-02-22** - **Dashboard Schedule Stats**: Added `get_all_agents_schedule_counts()` method to `db/schedules.py:719-743`. Returns schedule counts (total and enabled) per agent. Used by `GET /api/agents/execution-stats` endpoint to populate `schedules_total` and `schedules_enabled` fields. Dashboard AgentNode now displays "X/Y schedules" with "(paused)" indicator when autonomy disabled.

**Updated 2026-02-21** - **Bug Fix (EXEC-023)**: Fixed scheduled executions missing `claude_session_id`. The dedicated scheduler service (`src/scheduler/`) had its own code path for task execution that was not capturing `session_id` from agent responses. Four files were updated:
- `src/scheduler/models.py:85` - Added `session_id` field to `AgentTaskMetrics` dataclass
- `src/scheduler/agent_client.py:176-224` - `_parse_task_response()` now extracts `session_id` from agent response
- `src/scheduler/database.py:233-284` - `update_execution_status()` accepts and stores `claude_session_id` parameter
- `src/scheduler/service.py:483-493` - Passes `task_response.metrics.session_id` to database update as `claude_session_id`

This enables "Continue Execution as Chat" for scheduled executions (previously only worked for manual task executions via backend `/task` endpoint).

**Updated 2026-02-21** - **Bug Fix (EXEC-023)**: Fixed `DatabaseManager.update_execution_status()` wrapper in `src/backend/database.py:1295-1299` - was missing `claude_session_id` parameter. This affected all code paths that update execution status (scheduled tasks, manual tasks, chat executions). The underlying `db/schedules.py:update_execution_status()` (lines 559-610) already supported the parameter for the "Continue Execution as Chat" feature.
**Updated 2026-02-21** - **PERF-001 Performance Optimization**: List endpoint now returns `ExecutionSummary` (excludes large text fields). Task details fetched on-demand. See [tasks-tab.md](tasks-tab.md) for full implementation details.
**Updated 2026-02-20** - **Configurable Timeout and Allowed Tools**: Per-schedule execution configuration - custom timeout (5m-2h) and tool restrictions. See "Per-Schedule Execution Configuration" section below.
**Updated 2026-02-15** - **Claude Max Subscription Support**: Scheduled executions now work with Claude Max subscription authentication. If agent has OAuth session from `/login` stored in `~/.claude.json`, scheduled tasks use the subscription instead of requiring `ANTHROPIC_API_KEY`. See "Authentication" section in Schedule Execution Flow.
**Updated 2026-02-11** - **SCHEDULER CONSOLIDATION**: Embedded scheduler removed. All references updated to dedicated scheduler (`src/scheduler/`). Manual triggers routed through scheduler. Activity tracking via internal API.
**Updated 2026-01-29** - FIXED: Scheduler sync bug - new schedules now work without restart (next_run_at calculated in DB layer + periodic sync)
**Updated 2026-01-29** - Added Dashboard Timeline Integration section (TSM-001) with full data flow, frontend implementation, and visual design details
**Updated 2026-01-29** - Added MCP Integration section with 8 schedule management tools
**Updated 2026-01-15** - Added timezone handling note for UTC timestamps with 'Z' suffix
**Updated 2026-01-12** - Added "Make Repeatable" flow documentation - create schedule from existing task via calendar icon in Tasks tab
**Updated 2026-01-11** - Execution record created BEFORE activity tracking for proper `related_execution_id` linkage. Manual trigger now has full activity tracking with queue integration.
**Updated 2025-01-02** - Scheduler now uses `AgentClient.task()` instead of `AgentClient.chat()` for raw log format compatibility with execution log viewer
**Updated 2025-12-31** - Documented access control dependencies and AgentClient service (Plan 02/03 refactoring)
**Updated 2025-12-29** - Fixed API endpoint line numbers to match current schedules.py (post-refactoring)
**Updated 2025-12-06** - Added Execution Queue integration documentation

---

## Dashboard Timeline Integration (TSM-001)

**Added**: 2026-01-29

Enabled schedules are visualized on the Dashboard Timeline as purple triangle markers at their `next_run_at` positions.

### Data Flow

```
Dashboard.vue                    network.js                     Backend
     |                               |                              |
     | onMounted()                   |                              |
     +----> fetchSchedules() -----> GET /api/ops/schedules -----> ops.py:427
     |                               |   ?enabled_only=true         |
     |                               |                              |
     |      schedules.value <------ [{id, agent_name, name, --------|
     |                               |   cron_expression,           |
     |                               |   next_run_at, enabled}]     |
     |                               |                              |
     | :schedules="schedules"        |                              |
     +----> ReplayTimeline.vue       |                              |
                |                    |                              |
                | scheduleMarkers    |                              |
                | (computed)         |                              |
                v                    |                              |
          Purple triangles at        |                              |
          next_run_at positions      |                              |
```

### Frontend Implementation

**Store** (`network.js:54, 1214-1225`):
```javascript
const schedules = ref([])

async function fetchSchedules() {
  const response = await axios.get('/api/ops/schedules', {
    params: { enabled_only: true }
  })
  schedules.value = response.data.schedules || []
}
```

**Dashboard** (`Dashboard.vue:159, 424`):
```javascript
// In onMounted
await networkStore.fetchSchedules()

// Pass to ReplayTimeline
<ReplayTimeline :schedules="schedules" ... />
```

**ReplayTimeline** (`ReplayTimeline.vue:799-834, 312-322, 1014-1034`):
- `scheduleMarkers` computed property filters and positions markers
- SVG `<polygon>` renders purple downward triangles
- Click navigates to `/agents/{agent_name}?tab=schedules`
- Hover shows tooltip with schedule name, next run time, cron expression, message preview

### Timeline Extension for Future Schedules

The timeline now extends into the future to show upcoming schedule markers (`ReplayTimeline.vue:534-545`):

```javascript
// Extend timeline into future to show upcoming schedule markers
if (props.schedules && props.schedules.length > 0) {
  const futureScheduleTimes = props.schedules
    .filter(s => s.next_run_at && s.enabled)
    .map(s => getTimestampMs(s.next_run_at))

  if (futureScheduleTimes.length > 0) {
    const furthestSchedule = Math.max(...futureScheduleTimes)
    maxEnd = Math.max(maxEnd, furthestSchedule + futurePaddingMs)
  }
}
```

### Visual Design

- **Shape**: Downward-pointing triangle (8px wide x 8px tall)
- **Color**: Purple (`#8b5cf6`) - matches scheduled execution bar color
- **Position**: Top of agent row at `next_run_at` timestamp
- **Interaction**: Hover shows tooltip, click navigates to Schedules tab

### See Also

- `docs/requirements/TIMELINE_SCHEDULE_MARKERS.md` - Requirements document
- `dashboard-timeline-view.md` - Full timeline documentation with Test Case 9
- `replay-timeline.md` - ReplayTimeline component with Section 5a

---

## Trinity Connect Integration

A scheduled run reaches Trinity Connect clients (`/ws/events`) as the backend's `agent_activity` for its dispatch activity: see [WebSocket Events](#websocket-events). The scheduler sends no event of its own, and a skipped run has no live signal (#4813).

### Use Case: Event-Driven Coordination

External Claude Code instances can listen for an agent's run to finish:

```bash
# Wait for the next activity of my-agent that completes
./trinity-listen.sh my-agent completed
# On event: Claude Code receives JSON, can fetch results, continue work
```

The listener matches on the agent and on `activity_state`, whatever started the run. To pick out a scheduled run, take the start event whose `details.triggered_by` is `"schedule"` and wait for the same `activity_id` to close.

### Related Documentation

- **Trinity Connect**: [trinity-connect.md](trinity-connect.md) - Full feature flow for `/ws/events` endpoint
- **Scheduler Service**: [scheduler-service.md](scheduler-service.md) - Standalone scheduler implementation

---

## Per-Schedule Execution Configuration (Added 2026-02-20)

Each schedule can now specify custom timeout and tool restrictions for its execution.

### Configuration Fields

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `timeout_seconds` | INTEGER | 900 | Execution timeout in seconds (5m-2h range) |
| `allowed_tools` | TEXT (JSON) | NULL | JSON array of tool names, NULL = all tools allowed |

### Timeout Options

The frontend provides preset timeout options via a dropdown (`SchedulesPanel.vue:100-111`):

| Option | Value (seconds) | Use Case |
|--------|-----------------|----------|
| 5 minutes | 300 | Quick status checks, simple queries |
| 15 minutes | 900 | Standard tasks (default) |
| 30 minutes | 1800 | Complex analysis, multi-step operations |
| 1 hour | 3600 | Large codebase operations, research tasks |
| 2 hours | 7200 | Long-running analysis, heavy processing |

### Allowed Tools

When `allowed_tools` is set, only the specified tools can be used during execution. The frontend provides a categorized multi-select UI (`SchedulesPanel.vue:114-152`).

**Tool Categories** (`SchedulesPanel.vue:611-647`):

| Category | Tools | Description |
|----------|-------|-------------|
| Files | Read, Write, Edit, NotebookEdit | File system operations |
| Search | Glob, Grep | File and content search |
| System | Bash | Command execution |
| Web | WebFetch, WebSearch | Internet access |
| Advanced | Task (Agents) | Sub-agent delegation |

**Common Configurations:**
- Read-only operations: `["Read", "Glob", "Grep"]`
- No shell access: `["Read", "Write", "Edit", "Glob", "Grep", "WebFetch"]`
- Research only: `["Read", "Glob", "Grep", "WebFetch", "WebSearch"]`
- Unrestricted (default): `null` (all tools allowed)

### Data Flow

```
Frontend                          Backend                           Scheduler                         Agent
--------                          -------                           ---------                         -----
SchedulesPanel.vue               routers/schedules.py              service.py                        agent-server.py

POST /api/agents/{name}/         create_schedule()
schedules                        |
{                                v
  name: "...",                   db/schedules.py:141-214
  timeout_seconds: 1800,         create_schedule()
  allowed_tools: ["Read",...]    - Validate cron
  model: "claude-opus-4-6"       - JSON.dumps(allowed_tools)
}                                - INSERT with timeout_seconds,
                                   allowed_tools, model columns
                                 |
                                 v
                                 201 Created

                                                                   (within 60s sync)
                                                                   _sync_schedules()
                                                                   Detects new schedule
                                                                   APScheduler.add_job()

                                                                   (cron fires)
                                                                   _execute_schedule_with_lock()
                                                                   |
                                                                   v
                                                                   db.create_execution(
                                                                     model_used=schedule.model)
                                                                   |
                                                                   v
                                                                   client.task(
                                                                     message,
                                                                     timeout=schedule.timeout_seconds,
                                                                     allowed_tools=schedule.allowed_tools,
                                                                     model=schedule.model
                                                                   )
                                                                   |
                                                                   v
                                                                   agent_client.py:101-153
                                                                   POST /api/task                ──> Receives:
                                                                   {                                 - message
                                                                     message,                        - timeout_seconds
                                                                     timeout_seconds,                - allowed_tools
                                                                     allowed_tools,                  - model
                                                                     model,
                                                                     execution_id                    Claude Code CLI:
                                                                   }                                 --max-turns
                                                                                                     --allowedTools
                                                                                                     --model
```

### Backend Models

**ScheduleCreate** (`src/backend/db_models.py:107-118`):
```python
class ScheduleCreate(BaseModel):
    name: str
    cron_expression: str
    message: str
    enabled: bool = True
    timezone: str = "UTC"
    description: Optional[str] = None
    timeout_seconds: int = 900  # Default 15 minutes
    allowed_tools: Optional[List[str]] = None  # None = all tools allowed
    model: Optional[str] = None  # Model override (MODEL-001). None = agent default
```

**Schedule** (`src/backend/db_models.py:120-138`):
```python
class Schedule(BaseModel):
    # ... existing fields ...
    timeout_seconds: int = 900
    allowed_tools: Optional[List[str]] = None
    model: Optional[str] = None  # Model override (MODEL-001). None = agent default
```

**ScheduleUpdateRequest** (`src/backend/models.py:1574` — centralized per Invariant #14, #654):
```python
class ScheduleUpdateRequest(BaseModel):
    # ... existing fields ...
    timeout_seconds: Optional[int] = None
    allowed_tools: Optional[List[str]] = None
    model: Optional[str] = None  # Model override (MODEL-001)
```

### Scheduler Models

**Schedule dataclass** (`src/scheduler/models.py:29-48`):
```python
@dataclass
class Schedule:
    # ... existing fields ...
    timeout_seconds: int = 900
    allowed_tools: Optional[List[str]] = None
    model: Optional[str] = None  # Model override (MODEL-001). None = agent default
```

### Database Operations

**JSON Serialization** (`src/backend/db/schedules.py:165-168`, `289-291`):
```python
# On create/update:
allowed_tools_json = None
if schedule_data.allowed_tools is not None:
    allowed_tools_json = json.dumps(schedule_data.allowed_tools)

# On read (_row_to_schedule):
allowed_tools = None
if "allowed_tools" in row_keys and row["allowed_tools"]:
    allowed_tools = json.loads(row["allowed_tools"])
```

### Scheduler Dispatch

**`_call_backend_execute_task()`** (`src/scheduler/service.py`) forwards the schedule's config
to the backend in the dispatch payload. The scheduler makes no agent call itself.
```python
payload = {
    "agent_name": agent_name,
    "message": message,
    "triggered_by": triggered_by,
    "timeout_seconds": timeout_seconds,
    "async_mode": True,
}
if model:
    payload["model"] = model             # MODEL-001
if allowed_tools:
    payload["allowed_tools"] = allowed_tools
if execution_id:
    payload["execution_id"] = execution_id
# POST {backend_url}/api/internal/execute-task
```

### Scheduler Service

**Execution with config** (`src/scheduler/service.py`):
```python
result = await self._call_backend_execute_task(
    agent_name=schedule.agent_name,
    message=effective_message,
    triggered_by=triggered_by,
    model=schedule.model,                   # MODEL-001
    timeout_seconds=schedule.timeout_seconds,
    allowed_tools=schedule.allowed_tools,
    execution_id=execution.id,
    deliver_to_workspace_email=schedule.deliver_to_workspace_email,
)
```

### Frontend UI

**Timeout Dropdown** (`SchedulesPanel.vue:99-112`):
```html
<div>
  <label>Timeout</label>
  <select v-model="formData.timeout_seconds">
    <option :value="300">5 minutes</option>
    <option :value="900">15 minutes (default)</option>
    <option :value="1800">30 minutes</option>
    <option :value="3600">1 hour</option>
    <option :value="7200">2 hours</option>
  </select>
</div>
```

**Allowed Tools Multi-Select** (`SchedulesPanel.vue:114-152`):
- Toggle button: "All Tools (Unrestricted)" vs "Enable All"
- Categorized tool checkboxes (Files, Search, System, Web, Advanced)
- Visual indication: selected tools highlighted in indigo

**Schedule Card Display** (`SchedulesPanel.vue:244-255`):
```html
<!-- Shows timeout in schedule card -->
<span>{{ formatTimeout(schedule.timeout_seconds) }}</span>

<!-- Shows tool count if restricted -->
<span v-if="schedule.allowed_tools">
  {{ schedule.allowed_tools.length }} tools
</span>
```

### Files Changed

| File | Line Numbers | Changes |
|------|--------------|---------|
| `src/backend/database.py` | Migration | Added `timeout_seconds`, `allowed_tools` columns |
| `src/backend/db_models.py` | 106-135 | `ScheduleCreate`, `Schedule` model updates |
| `src/backend/routers/schedules.py` | 76-86, 88-103 | `ScheduleUpdateRequest`, `ScheduleResponse` |
| `src/backend/db/schedules.py` | 66-91, 165-168, 283, 289-291 | JSON serialization, row mapping |
| `src/scheduler/models.py` | 45-46 | `Schedule` dataclass fields |
| `src/scheduler/database.py` | Row mapping | Parse `timeout_seconds`, `allowed_tools` |
| `src/scheduler/agent_client.py` | (removed in v0.7.0) | Originally accepted/forwarded `allowed_tools`; today `_call_backend_execute_task` in `src/scheduler/service.py` puts it in the backend dispatch payload |
| `src/scheduler/service.py` | 473-480 | Pass config to `client.task()` |
| `src/frontend/src/components/SchedulesPanel.vue` | 99-152, 244-255, 599-672, 875-880 | UI components, helpers |

### Security Considerations

1. **Tool Restrictions**: Allows limiting agent capabilities per-schedule (e.g., read-only schedules)
2. **Timeout Limits**: Prevents runaway executions (max 2 hours)
3. **JSON Validation**: Backend validates `allowed_tools` is a list before serialization
4. **Null Semantics**: `null` means unrestricted (all tools), `[]` means no tools allowed

---

## Related Flows

- **Integrates With**:
  - Execution Queue (`execution-queue.md`) - All scheduled executions go through queue (Added 2025-12-06)
  - Activity Stream (`activity-stream.md`) - Schedule activities tracked persistently
  - **Dashboard Timeline** (`dashboard-timeline-view.md`, `replay-timeline.md`) - Schedule markers show `next_run_at` on timeline (TSM-001, Added 2026-01-29)
  - **Trinity Connect** (`trinity-connect.md`) - Filtered event broadcast for external listeners (Added 2026-02-05)
- **Upstream**:
  - Tasks Tab (`tasks-tab.md`) - "Make Repeatable" button emits `create-schedule` event to pre-fill schedule creation form (Added 2026-01-12)
- **Related**:
  - Model Selection (`model-selection.md`) - Per-schedule model override (MODEL-001, Added 2026-03-02)
  - ~~Agent Chat~~ (`agent-chat.md` - DEPRECATED) - Chat API still uses queue; user now uses Terminal ([agent-terminal.md](agent-terminal.md))
  - MCP Orchestration (`mcp-orchestration.md`) - All three sources share the queue
