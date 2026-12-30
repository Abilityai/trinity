# Requirements — Scheduling, Autonomy, Pipelines & Loops

> Part of Trinity's requirements set. Index & write-path rule: [requirements.md](../requirements.md).

---

## 10. Scheduling & Autonomy

### 10.1 Agent Scheduling
- **Status**: ✅ Implemented (2025-11-28)
- **Description**: Cron-based automation with APScheduler
- **Key Features**: Schedule CRUD, timezone support, execution history, manual trigger
- **One run at a time, one name per agent (#4892)**: a manual or webhook trigger while a run of the schedule is starting or in flight (`running`/`queued`) starts nothing and answers `already_running` with that run's `execution_id`; a schedule whose name (trimmed, case-insensitive) another live schedule of the same agent already has is refused on create and on a rename that changes the name with 409 `schedule_name_taken`, naming the existing one (saving a pre-existing duplicate with its name unchanged still works); a cron fire while a manual run of the schedule is in flight is recorded as skipped, naming that run
- **Run tier**: what tier a schedule's runs get, and why, is shown on every schedule read: `requirements/auth.md` §2.12.1 (#4281)
- **Flow**: `docs/memory/feature-flows/scheduling.md`

#### 10.1.1 The agent's owner stops a schedule someone else created (abilityai/trinity-enterprise#1627)
- **Status**: ✅ Implemented (2026-12-17). Open source, no entitlement gate: schedules and sharing are core.
- **Why**: the owner could already switch such a schedule off, but with no record and nobody told; deleting it needed a take-over; its webhook kept starting runs while it was off; and its creator could still edit, switch on and delete it after losing access to the agent.
- **Who may do what**:
  - **Disable / enable** (`POST …/disable`, `…/enable`): the agent's owner tier, as before (the owner, an admin, an agent key at its owner's tier). The creator switches their own schedule through `PUT {enabled}`. The creator may switch a schedule on again after the owner switched it off (no hold).
  - **Delete**: the creator, the agent's owner, or an admin. The owner's right is a person's (a JWT or their own `user` key) and is bound to the creator read in the same statement, so a take-over between the read and the write refuses the delete.
  - **Edit**: still the creator or an admin. The owner's edit is refused 403 `schedule_edit_creator_only`, whose message offers a take-over only when `can_take_over` would be true.
  - **An agent's key** edits or deletes only a schedule its own owner created; any other is refused 403 `schedule_created_by_another_person`, on an admin-owned agent too. The system key keeps today's rule. Disable and enable are unchanged.
  - **The creator** edits, switches and deletes only while they have access to the agent: `PUT` and `DELETE` answer the uniform 404 otherwise, like the read.
- **The webhook**: switching off a schedule someone else created also turns its webhook off (`webhook_enabled = 0`; the token, the URL and the signing secret are kept), so a call answers 403; a new URL made for it meanwhile stays off too. Switching it on again, by anyone (the fleet resume included), turns it back on. The creator switching their own schedule off leaves the webhook alone (webhook-only schedules rely on it). The owner's or an admin's disable stops the webhook also when the schedule is already off, as a webhook-only schedule is: only the webhook changes, recorded and told like any stop. In the panel that is **Turn off** in the schedule's webhook section, because its switch there would enable it (trinity-enterprise#1623).
- **The record**: every enable, disable and delete that changed the schedule writes an audit row, `configuration/schedule_enabled | schedule_disabled | schedule_deleted`, target the agent, with the schedule id and name, the creator's id, and the key used (`mcp_key_id`, `mcp_scope`); `schedule_disabled` also says whether the webhook was stopped. Never the prompt, never an address. A switch to the state it already has, or a second delete, writes nothing, unless that switch off stopped the webhook (above).
- **The creator is told** when someone else disables or deletes their schedule (not when it is switched on, not for their own change):
  - an agent notification (category `schedule`), which everyone with access to the agent sees, polled, not broadcast;
  - a mail to the creator's own account address, only when this install's own mail provider can send (never relayed);
  - neither, when the creator can no longer open the agent (10.1.2);
  - both name who acted by role only ("The agent's owner", "An admin", "The agent"), never a username, and carry the schedule name bounded (control characters removed, at most 120 characters); the mail subject is fixed;
  - at most 5 per schedule per hour, so switching it off and on cannot flood anyone;
  - both run after the response is sent; neither can fail or delay the action.
- **Stated limits**: the creator can switch it on again, or create the same schedule again, while they have access; a run already started, queued or waiting for an approval still runs; the admin pause-all, resume-all and emergency stop tell nobody, and resume-all switches these schedules on too; after a person is removed from the agent, their schedules no longer run (10.1.2); in a shared person's turn the agent's key may still disable any schedule (a deliberate rule, now recorded); restoring a deleted schedule is admin-only, through the API.
- **Tests**: `tests/unit/test_ent1627_owner_stops_schedule.py`; `src/frontend/tests/unit/scheduleStop1627.mount.spec.js`

#### 10.1.2 A seated person's schedules, and a creator who lost access (abilityai/trinity-enterprise#1623)
- **Status**: ✅ Implemented (2026-12-17). The seat part is inert without a registered seat provider (no entitlement check, as for seat reach); the access check, its alert and the dialogs are open source.
- **Set up from a chat**: in a seated person's turn, the agent's key may create a schedule on its own agent (`POST …/schedules`; a sibling agent keeps the 403), recorded as that person, never as the agent's owner. Only while that person's seated turn, named by the request's turn header, is the one restricted turn running on the agent; anything else keeps the 403 `standing_work_refused`, and every other standing-work route stays refused in a seated turn. The route's row in the route-tier table carries `seat_turn_records_person`; the fence decides once (`turn_tier_service.seat_turn_schedule_person`) and the route reads that answer (`dependencies.seat_turn_schedule_person`).
- **The read**: `runs_as: seat` for a schedule whose creator is seated on the agent (reason `creator_seated`); with the owner's seat reach off, `shared_person` with reason `seat_reach_off`, and take-over is offered. A member's schedule still reads `owner`. The panel names whose seat it is in a quiet line, with no warning badge.
- **The owner's switch**: turning seat reach off raises one operator-queue row per seated creator at that moment (`schedule_runs_restricted`, cause `seat_reach_off`); turning it on again clears it. A seat that ends raises its row at the schedule's next run, with the cause `creator_not_owner_tier`.
- **A creator who can no longer open the agent** (removed from its sharing, suspended, or the account gone): their schedules do not run. Each run is refused at dispatch (`/api/internal/execute-task`), whichever way it came (the timer, Run now, the webhook, a retry): the run fails with `schedule_creator_lost_access` and nothing starts. Run now is refused up front with 409 and the same code, and the panel shows "Does not run" with Run now switched off. The schedule itself is not changed; the owner gets one operator-queue row per creator (cause `creator_lost_access`), and can take it over (it then runs as the owner's) or delete it. A schedule with no recorded creator, the agent owner's own, and an active admin's keep running; a suspended admin's stops like anyone's. A read that fails refuses nothing.
- **Nobody outside the agent is told**: when someone else disables or deletes a schedule whose creator can no longer open the agent, neither the notification nor the mail goes out, and the dialogs say so. The read carries `created_by_has_access` beside `created_by` (the owner tier only).
- **Stated limits**: while the owner's own turn runs beside the seated person's, a schedule the key creates in that time can be recorded as the seated person's; it never gets more access than the owner's turn already has. A seat that ends raises its alert at the schedule's next run, and that run already has a shared person's access. A run that started before the seat ended or the access was removed finishes with the access it started with. A schedule set up from a seated turn delivers to no Workspace (the key may address only its owner, whom the person may not address). A suspended owner's own schedules are left as they were. A schedule with retries set records each retry as refused the same way, up to its retry count. The create dialog still tells a seated person that their schedule has no shell.
- **Tests**: `tests/unit/test_ent1623_seat_schedules.py`; `src/frontend/tests/unit/scheduleSeat1623.mount.spec.js`

### 10.2 Autonomy Mode
- **Status**: ✅ Implemented (2026-01-01); gate semantics corrected 2026-08-03 (#1945)
- **Description**: Master gate for agent autonomous operation
- **Key Features**: Dashboard toggle; gates every cron fire for the agent
- **Flow**: `docs/memory/feature-flows/autonomy-mode.md`

#### 10.2.1 Autonomy is a Gate, Not a Bulk Edit (#1945)
- **Status**: ✅ Implemented (2026-08-03)
- **GitHub Issue**: #1945
- **Description**: `set_autonomy_status_logic` used to loop `db.set_schedule_enabled(id, enabled)` over every schedule on the agent, unfiltered and in both directions — so the agent-level gate and the per-schedule `enabled` flag shared one write path and only one survived. The first toggle destroyed per-schedule intent: an owner-disabled (or template-authored `enabled: false`) schedule was silently re-armed on the next autonomy-on, and autonomy-off was a set-all rather than a pause. Since a template can materialize up to 20 declared schedules at creation, one unrelated toggle could arm all of them at once (LLM cost amplification).
- **Requirement**: the autonomy toggle MUST write only `agent_ownership.autonomy_enabled`. Per-schedule `enabled` is owner intent — nothing may rewrite it except an explicit per-schedule change (Schedules tab / `POST .../schedules/{id}/enable|disable` / `update_schedule`) or an explicit admin fleet op (`/api/ops/schedules/pause|resume`, `emergency_stop`).
- **Enforcement**: the scheduler's cron-only gate (`src/scheduler/service.py::_execute_schedule_with_lock` → `get_autonomy_enabled`) is authoritative and unchanged — it now carries the whole load, so an enabled schedule on a paused agent is a normal state: skipped, no execution row, `next_run_at` projection advanced (#1472), shown in the UI as "Will not fire — autonomy off" (#1796). A manual trigger still bypasses autonomy by design.
- **No schema change**: the fix is the removal of a write — no new column, no migration, nothing to keep in dual track.
- **Upgrade behavior**: existing rows are never rewritten. An agent already flattened to all-disabled by a pre-#1945 toggle stays that way (the erased intent is unrecoverable); the toggle response says so explicitly instead of silently re-arming.
- **API**: `PUT /api/agents/{name}/autonomy` drops `schedules_updated` (a count of a write that no longer happens) in favor of `total_schedules`, `enabled_schedules`, and a server-authored `message`.
- **Tests**: `tests/unit/test_1945_autonomy_preserves_schedule_intent.py` (AC5 off→on cycle, no-write proof via unchanged `updated_at`/`next_run_at`, response contract, scheduler-gate source pin); `tests/unit/test_1557_autonomy_breaker_decoupled.py` updated — its "still suppresses proactive work" guard now pins the gate write and forbids the fan-out.

### 10.3 Execution Queue
- **Status**: ✅ Implemented
- **Description**: Redis-based queue preventing parallel execution conflicts
- **Flow**: `docs/memory/feature-flows/execution-queue.md`

### 10.4 Execution Termination
- **Status**: ✅ Implemented (2026-01-12)
- **Description**: Stop running executions via process registry
- **Key Features**: SIGINT/SIGKILL flow, queue release, activity tracking
- **Flow**: `docs/memory/feature-flows/execution-termination.md`

### 10.4.1 Signal-Exit Classification Correctness (#904)
- **Status**: ✅ Implemented (2026-05-21)
- **GitHub Issue**: #904
- **Description**: When a Claude subprocess inside an agent container is killed by an external signal (SIGKILL from cgroup OOM, schedule timeout, operator cancel), the error path must classify it as a signal kill — not as a subscription auth failure. Previously, the chat (`/api/chat`) path on the agent server lacked the `_classify_signal_exit` call that the headless path had (added by #516), so the same OOM kill produced different error strings depending on which entry point dispatched the work. The fallback heuristic in `headless_executor.py` also worded the zero-tokens 503 detail as "(possible authentication issue)", which downstream substring matchers in `services/subscription_auto_switch.py` and `src/scheduler/service.py` treated as a real auth signal — firing a futile SUB-003 auto-switch on every cgroup OOM and burning the 2h skip-list slot for the alternative subscription.
- **Key Features**:
  - Chat path (`docker/base-image/agent_server/services/claude_code.py`) now calls `_classify_signal_exit(return_code, metadata)` before the generic `if return_code != 0` block — same contract as the headless path. SIGKILL/SIGTERM/SIGINT exits raise 504 with the explicit "Execution terminated by SIGKILL after N tool calls / M turns" detail.
  - `headless_executor.py` zero-tokens fallback (the `return_code > 0 and input_tokens == 0 and output_tokens == 0` branch) no longer says "authentication issue" — the new detail is `"Execution failed with no output (exit code N): {stderr}"`. The dedicated "Authentication failure" 503 raised on a confirmed `is_auth_failure_message` match a few lines above remains the only path that surfaces the auth phrasing. When the stream itself named an error (`metadata.error_message`, e.g. `API Error: 400 Output blocked by content filtering policy`), that text is the detail instead — `"Execution failed: {error}"` — and outranks stderr; the "no output" wording and the OOM/timeout guess are for a run where neither said why (#3340).
  - `_diagnose_exit_failure` (line 155, `error_classifier.py`) no longer returns the bare "Subscription token may be expired or revoked. Generate a new one with 'claude setup-token'." string for the OAuth-without-API-key case. The new wording is "Process failed with exit code N and no diagnostic output. Common causes: OOM kill (raise agent memory), schedule timeout (extend timeout_seconds), expired subscription token (`claude setup-token`)." — it lists token expiry as one of several possibilities instead of declaring it the diagnosis.
- **SUB-003 interaction**: see §20.4 — `is_auth_failure` now skips messages containing signal/OOM/timeout markers so even if a residual wording carries an indicator, an unambiguous SIGKILL won't trigger auto-switch.
- **Files**:
  - `docker/base-image/agent_server/services/claude_code.py` — wire `_classify_signal_exit`
  - `docker/base-image/agent_server/services/headless_executor.py` — reword zero-tokens 503
  - `docker/base-image/agent_server/services/error_classifier.py` — reword `_diagnose_exit_failure` OAuth-only branch
  - `src/backend/services/subscription_auto_switch.py` — negative markers in `is_auth_failure`
  - `src/scheduler/service.py` — same negative markers in `_is_auth_failure`

### 10.4.2 Backend Agent-Call Semaphore (#904 RC-1)
- **Status**: ✅ Implemented (2026-05-21)
- **GitHub Issue**: #904 (RC-1 surface)
- **Description**: Backpressure on outbound agent HTTP calls from
  `task_execution_service.agent_post_with_retry`. Before this, one
  misbehaving agent whose `/api/chat` or `/api/task` held for several
  minutes could leave N parallel coroutines `await`ing on `httpx.post`
  while each periodically issued **synchronous** `sqlite3` calls
  (`db/connection.py`). Under enough contention the synchronous
  writes stalled the event loop long enough that the Docker
  healthcheck (10s) flipped the backend to `unhealthy` and the
  dashboard's parallel API fan-out (`/api/agents`,
  `/api/ops/fleet/health`, `/api/operator-queue?status=pending`,
  `/api/agents/execution-stats`) appeared frozen to the operator.
  Restarting the offending agent container was the only workaround.
- **Key Features**:
  - **Per-agent semaphore** sized to the agent's
    `max_parallel_tasks` (default 3, set via
    `db.get_max_parallel_tasks`). Lazily created the first time a
    call to that agent reaches the wrapper. Limits how many backend
    coroutines can be mid-call to a single agent at once — a
    misbehaving agent can never dominate the backend's available
    coroutines beyond its own ceiling.
  - **Global semaphore** capped at
    `BACKEND_AGENT_CALL_LIMIT` env var (default 8). Bounds the total
    fan-out across all agents. With a default of 8, the backend
    always has spare async capacity for dashboard / health requests
    even when every agent is mid-call.
  - **Backward-compatible queue wait**: acquires use
    `asyncio.wait_for(..., timeout=BACKEND_AGENT_CALL_QUEUE_TIMEOUT_S)`
    with a **default of 3600s** — matches the platform's max
    `execution_timeout_seconds` (TIMEOUT-001, default 3600s, #665).
    Pre-#904 the worst-case wall-clock per call was the agent
    timeout (~610s default); 3600s leaves a generous margin so any
    call that would have eventually succeeded still does. The cap
    is NOT a "fail short-tail calls fast" knob — it's a deadlock
    safety valve (see below). Past the timeout the wrapper raises
    `BackendAgentCallBudgetExhausted`, translated to HTTP 503 in
    `execute_task` / `routers/chat.py`. Set
    `BACKEND_AGENT_CALL_QUEUE_TIMEOUT_S=0` to disable entirely (opt-in
    — accepts deadlock risk for zero false 503s).
  - **Deadlock safety valve**: agent-to-agent chains
    (`chat_with_agent` MCP tool, X→Y→Z collaborations) can
    deadlock when concurrent chain depth exceeds the global
    semaphore. Each chain holds a slot for its outer caller while
    waiting on the next hop, which itself wants a slot. With
    `cap=8` and >8 simultaneous deep chains the system would hang
    forever without a timeout. The 3600s ceiling surfaces such a
    deadlock as a 503 within an hour, lets the queue drain, and
    keeps the system unstuck.
  - **Fail-closed-but-fair**: when the per-agent or global cap is
    saturated, the caller waits the configured timeout, then 503s.
    The agent's task-execution slot
    (`CapacityManager.admit`) is released on the 503 path so the
    same `execution_id` can be retried.
  - **Configurable** via env vars (no DB schema change):
    - `BACKEND_AGENT_CALL_LIMIT` (int, default 8) — global cap
    - `BACKEND_AGENT_CALL_QUEUE_TIMEOUT_S` (float, default 3600) —
      acquire timeout; 0 = wait forever
- **Observability**:
  - `[TaskExecService] Acquired agent-call slot for {agent} (agent_inflight=N/M, global_inflight=K/L)`
    on every successful acquire (debug level for hot path).
  - `[TaskExecService] Backend call budget exhausted for {agent}
    after {wait_ms}ms (agent_cap={N}, global_cap={M})` warning on
    timeout — surfaces in Vector platform.json.
- **Out of scope (separate follow-ups)**:
  - **Sync→async DB**: the sqlite3 calls that stall the event loop
    remain synchronous. The semaphore mitigates the contention by
    bounding fan-out, but a true fix needs
    `run_in_executor`-wrapped DB calls. Larger refactor; tracked
    separately.
  - **RC-4 cgroup OOM observability**: not addressed in this PR.
- **Files**:
  - `src/backend/services/task_execution_service.py` — semaphore
    primitives + `agent_post_with_retry` integration
  - `src/backend/services/agent_call_limiter.py` — extracted
    primitives (kept slim — module-level singletons +
    `BackendAgentCallBudgetExhausted` exception)
  - `src/backend/config.py` — env-var read of the two new knobs
  - `docker-compose.yml` — env-var pass-through for backend service

### 10.4.3 Completed-Turn Recovery on `error_during_execution` (#1870)
- **Status**: ✅ Implemented (2026-08-02)
- **GitHub Issue**: #1870
- **Description**: Claude Code can report a `result` line with `is_error: true` /
  `subtype: error_during_execution` for a turn that actually **finished**. The
  reproduction is a fan-out turn: the model reaches `stop_reason: end_turn`, a
  background subagent's `<task-notification>` lands *after* it, the follow-on turn
  is interrupted, and the CLI's terminal-state check sees a non-terminal last
  message — so it reports the whole turn as failed
  (`[ede_diagnostic] result_type=user last_content_type=n/a stop_reason=null`).
  `_finalize_headless_result` treated that as terminal and raised HTTP 502,
  discarding a complete assistant answer that was sitting on disk. Observed 4× in
  ~30 runs of one schedule. The existing #678 recovery could not be reused: its
  boundary walk anchors on the newest string-content user record, and the trailing
  `<task-notification>` **is** one — so the boundary lands *past* the completed
  answer and the forward scan returns nothing. The notification is inside any
  plausible time window, so adding a `since` parameter would not have helped
  either; the boundary rule itself was the defect.
- **Key Features**:
  - New additive recovery surface
    `jsonl_recovery._recover_completed_turn_from_jsonl(session_id, since_iso)`,
    consulted from inside the existing `execution_error` branch via
    `headless_executor._try_recover_completed_turn(ctx)` — a thin wrapper over the
    shared core `_recover_completed_turn_into`, which the sync chat path
    (`claude_code._execute_claude_code_once`) also consults since #2968. On a hit the recovered
    text becomes the response and the turn returns **200 / SUCCESS**; on a miss the
    502 is unchanged. `_recover_response_from_jsonl` (#678) is **not modified**.
  - **Three independent gates, all required** — *main-thread only* × *turn-scoped* ×
    *finished*. "Finished" is on-disk `message.stop_reason == "end_turn"`, and the
    **last** qualifying assistant record must *itself* carry it (an interrupted
    mid-tool thread cannot be rescued by an earlier marker). `max_tokens` and
    `stop_sequence` are rejected. Sub-thread records (`isSidechain` / `isMeta`) are
    excluded from marker selection, the boundary walk **and** text collection — a
    subagent's `end_turn` plus its string-content prompt otherwise satisfy both the
    marker and boundary tests, so a crashed main thread would return 200 carrying a
    subagent's internal thought.
  - **The recovered answer is the marker message's `message.id` group, fail-closed
    when that group holds no text** — never a text window ending at the marker. A
    thinking-enabled final message is written as *two* records sharing one
    `message.id` (`thinking` then `text`), and **both** carry `end_turn`; measured
    over 1,075 real transcripts, **40.6% of markers are thinking-only**.
    `_read_jsonl_records` drops the final partial line on an interrupted write —
    and this bug *is* the interrupted-tail case — so a window rule would silently
    store the turn's narration *without* the answer as a 200 SUCCESS, with no error
    and no retry. Grouping by `message.id` is also exactly `result_text` semantics,
    so a recovered response is the same artifact a clean success stores. A marker
    carrying no `message.id` (unobserved — 0 of 6,663 corpus markers) falls back to a
    `(boundary, marker]` window walk, but **only after the marker record is confirmed
    to carry text itself**: without an id the thinking/text split cannot be grouped,
    so an unguarded window would return the turn's earlier *narration* — answer
    absent — as a 200 SUCCESS, re-opening the same regression on the one path that
    would ever run if the field disappeared.
  - **Staleness guard**: the marker's timestamp must parse and fall within
    `[task_start_iso, now + 300s]`. Without the lower bound, an aborted turn on a
    `--resume` session would recover the *previous* turn's answer as this turn's
    success. The upper bound exists because `task_start_iso` is a naive-UTC value
    stamped `Z`, so a container clock ahead of UTC would fail **open**. An
    unparseable `since_iso` declines.
  - **Distinguishing signals — a recovered turn is SUCCESS but never
    indistinguishable from a clean one.** (1) `ExecutionMetadata.recovered_terminal`
    (agent-side, additive, defaulted) is the machine-readable marker, deliberately
    **separate** from `recovered_from_jsonl`, which #678 already sets whenever mere
    *telemetry* is back-filled from disk — overloading it would make "a reported
    failure became a success" unmeasurable. Both are set on recovery. (2) A
    `_RECOVERY_NOTICE` line is prepended to the response so an operator reading the
    deliverable cannot mistake it; it names the partial-checkpoint risk explicitly,
    because a recovered answer can legitimately be a mid-turn checkpoint rather than
    the final deliverable. The notice is part of the stored response and therefore
    flows into loop templating (`{{previous_response}}`) and fan-out joins — that is
    deliberate and pinned by test.
  - **Where each signal actually lands (verified, not assumed).**
    `task_execution_service.apply_result`'s success branch cherry-picks exactly six
    metadata keys (`cache_read_tokens`/`cache_creation_tokens`/`input_tokens`,
    `context_window`, `cost_usd`, `session_id`, `compact_events`) and drops the
    rest; `schedule_executions` has no metadata column, and the #1083 async callback
    converges on the same applier. So `recovered_terminal` — like `error_type` and
    `recovered_from_jsonl` before it — is **agent-side and on-the-wire only, not
    persisted to a DB column today**. The signals that genuinely survive onto the
    execution row are the **recovery notice** (it rides inside the stored `response`
    text) and the **agent log line** (captured by Vector). That makes the notice the
    only persisted operator-facing signal, not a secondary nicety — worth knowing
    before anyone proposes reducing it to a footnote. Teaching the backend to read
    `recovered_terminal` is a follow-up; `apply_result`'s success branch is the
    single chokepoint. The field is additive and defaulted, so an old backend with a
    new image is safe and a newer backend can start reading it with no coordination.
  - **Observability in both directions**: a hit logs
    `event=completed_turn_recovered_from_jsonl`; **every** decline logs
    `event=completed_turn_recovery_declined reason=<no_since_iso|file_missing|
    no_session_id|invalid_session_id|no_records|no_marker|marker_no_timestamp|
    future_marker|malformed_message|stale_marker|sub_thread_only|not_finished|
    no_boundary|no_text|exception>`. A fail-closed gate that silently stops firing is
    otherwise indistinguishable from "the bug never happened", so the reasons are
    deliberately split by **the action they imply**, not by where the code returned:
    `marker_no_timestamp` / `malformed_message` mean the on-disk format moved (fix
    the parser), `future_marker` means the container clock is wrong (fix the clock),
    while `stale_marker`, `sub_thread_only` and `not_finished` are the guard working
    as designed — `not_finished` (the turn was genuinely interrupted) being the
    expected steady-state decline, and it carries the observed `stop_reason` as a
    `stop_reason=<token>` field, echoed only when it matches `^[a-z_]{1,32}$` because
    the value comes from an untrusted file. Logs carry session id, that token and
    character counts only — never the text.
  - Recovery is scoped to `error_type == "execution_error"` only; `rate_limit` /
    `max_turns` / `authentication_failed` short-circuit above it and are unaffected.
    A recovery exception degrades to today's 502, never a 500.
- **⚠️ Coverage bound — permanent, with no fallback**: this reads a JSONL that only
  exists when session persistence is on. `headless_executor` auto-enables it for
  `timeout_seconds > 600` only, and `task_execution_service.execute_task` never
  passes `persist_session=True` — so **every schedule or webhook whose agent has
  `execution_timeout_seconds <= 600` writes no JSONL and #1870 remains unfixed for
  it, silently.** There is no in-memory alternative: stream-json carries no
  completion signal (`message.stop_reason` measured `None` in 179/179 real
  assistant records, versus 99.96% populated on disk). **The only operator lever is
  raising the agent's execution timeout above 600s** (`PUT /api/agents/{name}/timeout`,
  §10.7). When diagnosing "the fix isn't firing", check for
  `event=jsonl_persistence_auto_enabled` in the agent's logs *first* — its absence is
  the answer, not a gate problem.
- **Rollout**: the change is inside `trinity-agent-base`. A running fleet keeps
  discarding completed turns until `./scripts/deploy/build-base-image.sh` runs **and
  each agent is cold-recreated** (a plain restart does not always adopt, #1809).
- **Files**:
  - `docker/base-image/agent_server/services/jsonl_recovery.py` — `_recover_completed_turn_from_jsonl`, `_is_main_thread`, `_is_before`
  - `docker/base-image/agent_server/services/headless_executor.py` — `_try_recover_completed_turn`, `_recover_completed_turn_into` (shared core, #2968), `_RECOVERY_NOTICE`, the `execution_error` branch
  - `docker/base-image/agent_server/models.py` — `ExecutionMetadata.recovered_terminal`

### 10.4.4 Telemetry + Transcript on a Failing `error_during_execution` / 504 Row (#1853)
- **Status**: ✅ Implemented (2026-08-16)
- **GitHub Issue**: #1853
- **Description**: An execution that ends `error_during_execution` (Claude Code
  reports `is_error` with a non-terminal last message — commonly a fan-out whose
  `<task-notification>` lands after `stop_reason=end_turn` and interrupts the
  follow-on turn) was written to `schedule_executions` with **status + error
  string only**: no `claude_session_id`, no `cost`, no `execution_log`. Measured
  on an ops instance: 26 `success` rows all carried log + session_id + cost; 6
  `failed` rows carried none — the whole failure class was **undiagnosable after
  the fact**. This is the observability substrate for the Aug-14 "system agent
  identifies errors and proposes solutions" initiative (reliability lane; TOWARD
  the #1401 recovery-trace target). Two siblings shipped adjacent and did **not**
  touch this: #1944 (#1870) recovers only the *misclassified-completed* subclass
  to SUCCESS; #1938 (#1849) fixed only the error *string*.
- **Root cause (two structural gaps)**:
  1. **Agent**: the `execution_error` 502 raise carried a bare `detail="Execution
     error: <msg>"` — unlike the sibling 504 timeout path (`_timeout_504_detail`,
     #1201) which carries `{message, termination_reason, metadata}`.
     `ctx.metadata` (session_id, cost_usd, duration_ms, tokens, context_window)
     and `ctx.raw_messages` (the full stream-json transcript) were in scope at the
     raise but discarded.
  2. **Backend**: `apply_result`'s FAILED branch never passed `execution_log` /
     `claude_session_id` (the SUCCESS branch passes both, sanitized).
     `cost` / `context` already salvaged from the body — null only because the
     body was bare.
- **Chosen approach — B (inline the sanitized transcript)**: the FAILED branch
  **mirrors the SUCCESS branch** — it stores `execution_log =
  sanitize_execution_log(json.dumps(raw_messages))`, a derived `tool_calls`
  summary (#1741 — a summary, never a second transcript copy), `claude_session_id`
  (UUID-validated agent-side), and the already-salvaged cost/context. The
  transcript lives in the DB row, retrievable via the **same API as SUCCESS**,
  surviving agent stop **and** delete, inheriting the 30-day
  `execution_log_retention_days` window (#772). Chosen over a JSONL-survival-only
  approach because SUCCESS already inlines the full sanitized transcript (avg 573
  KB) on **every** run — failures are far rarer, so inlining on failure is
  *strictly cheaper* than the hot path already pays — and it needs **no** reaper
  keep-window, no new query, no reap race, and no retrieval endpoint. It also
  captures **short-timeout runs** (`timeout ≤ 600s`, no JSONL persisted): the
  transcript comes from in-memory `ctx.raw_messages`, not the on-disk JSONL, so it
  is not gated on #678 persistence.
- **Key Features**:
  - **Agent — `_execution_error_502_detail(ctx, message)`** (beside
    `_timeout_504_detail`): returns `{message, metadata, execution_log}` where
    `metadata = sanitize_dict(ctx.metadata.model_dump())` with `session_id`
    resolved as `metadata.session_id or ctx.claude_session_uuid` **and
    UUID-shape-validated** via `_valid_session_id`, and `execution_log =
    ctx.raw_messages`. The error `message` text is **byte-identical** to before
    (preserves #1938's error-string fix and the backend's resume-not-found
    self-heal, which reads `detail["message"]`).
  - **Agent — `_valid_session_id(x)`**: persists the fallback session id only when
    it matches the strict JSONL-filename UUID shape (mirrors the reaper's
    `_UUID_RE`), else `None`. The fallback source `ctx.claude_session_uuid` can be
    an untrusted `resume_session_id` (a log-forging vector — `sanitize_dict` does
    not strip newlines), so the validation is a security gate, not cosmetics.
  - **Agent — `_timeout_504_detail` gains the same** validated `session_id`
    fallback + `execution_log = ctx.raw_messages`, so the 504 timeout path now
    persists session_id + transcript **for real** (previously session_id was null
    whenever the reader wedged, and it carried no transcript). Both 502 and 504
    route through the same backend FAILED branch, so one backend change covers
    both.
  - **Backend — `_extract_agent_error` returns `(error_msg, metadata,
    execution_log)`**; the `except httpx.HTTPError` handler threads the extracted
    transcript + validated `session_id` onto the **existing**
    `TerminalEnvelope.execution_log` / `.session_id` fields (previously unset on
    failure).
  - **Backend — FAILED branch of `apply_result` mirrors the SUCCESS branch**:
    reuses the identical `sanitize_execution_log` + `extract_tool_calls`
    (defense-in-depth redaction happens at the backend applier, exactly as
    SUCCESS), and passes `execution_log` / `tool_calls` / `claude_session_id` into
    the **existing** `db.update_execution_status` call. No schema change
    (`execution_log` / `claude_session_id` / `cost` / `tool_calls` already exist
    and `update_execution_status` already accepts all of them). `duration_ms` is
    already computed inside `update_execution_status`.
- **Invariants respected**: **single terminal applier (#1483)** — only the payload
  of the *existing* FAILED branch is widened; **no** new CAS-writing path and
  `_write_terminal_and_gate` is untouched. **CAS-won close/emit contracts
  (#1578/#1804)** — every side-effect stays gated on the existing `won` bool; the
  new columns are added to the SET clause *above* the `if won and activity_id:`
  gate and **no predicate is widened**.
- **⚠️ Named residuals (the Aug-14 initiative must NOT assume every FAILED row
  carries telemetry)**: `_write_terminal_and_gate` terminals (backend-detected
  timeout / budget / crash) still land bare — they carry no agent metadata, and
  are out of the single-applier scope. The standalone-scheduler RETRY-001 FAILED
  writes (`src/scheduler/`) are also outside this applier. Both are follow-ups.
- **Graceful degrade / mixed-fleet**: `_extract_agent_error` already handles a
  bare-string `detail` (old image) — new-backend + old-image sends a bare string
  → `execution_log` / `session_id` stay null (= today's behaviour). Safe both
  directions.
- **Rollout**: the agent half is inside `trinity-agent-base`. A running fleet
  keeps writing bare FAILED rows until `./scripts/deploy/build-base-image.sh` runs
  **and each agent is cold-recreated** (a plain restart does not always adopt,
  #1809). The backend half is live on backend deploy.
- **Files**:
  - `docker/base-image/agent_server/services/headless_executor.py` —
    `_execution_error_502_detail`, `_valid_session_id`, the `execution_error`
    branch, `_timeout_504_detail`, and the corrected auto-persist comment (real
    behaviour is a 6h sweep / 1h age-guard = 1–7h effective, not "24h")
  - `src/backend/services/task_execution_service.py` — `_extract_agent_error`
    (3-tuple), the `except httpx.HTTPError` handler, `apply_result` FAILED branch

### 10.5 Model Selection for Tasks & Schedules (MODEL-001)
- **Status**: ✅ Implemented (2026-03-02)
- **Description**: Select which Claude model to use for task execution and scheduled runs
- **Key Features**: ModelSelector combobox with presets (Opus 4.5/4.6, Sonnet 4.5/4.6, Haiku 4.5), custom model input, localStorage persistence, model_used audit trail in execution records
- **Requirements**: `docs/requirements/MODEL_SELECTION_TASKS_SCHEDULES.md`

### 10.6 Scheduler Async Fire-and-Forget (SCHED-ASYNC-001)
- **Status**: ✅ Implemented (2026-03-11)
- **Requirement ID**: SCHED-ASYNC-001
- **GitHub Issue**: #101
- **Description**: Replace blocking HTTP call from scheduler to backend with async fire-and-forget dispatch + DB polling to prevent TCP connection drops during long-running tasks
- **Key Features**:
  - Backend accepts `async_mode=True` on `/api/internal/execute-task`, spawns background task, returns immediately
  - Scheduler POSTs with 30s timeout, then polls DB every `poll_interval` seconds until execution completes
  - Status overwrite guard: scheduler checks current DB status before marking exceptions as `failed`
  - Backward compatible: old backends without async_mode support work as sync fallback
  - Configurable `POLL_INTERVAL` env var (default 10s)
- **Root Cause**: TCP connection drops after 15-30 min on long-running scheduled tasks, causing false `failed` status even though agent work completed successfully

### 10.6.1 Conditional Schedule Pre-Check (SCHED-COND-001)
- **Status**: ✅ Implemented (2026-04-22)
- **Requirement ID**: SCHED-COND-001
- **GitHub Issue**: #454
- **Description**: Optional template-supplied hook that lets a scheduled cron tick be skipped deterministically — the scheduler calls a new internal backend endpoint which `docker exec`s the executable `~/.trinity/pre-check` file inside the target agent container; non-empty stdout becomes the chat prompt, empty stdout + exit 0 records a skipped execution. The hook is language-agnostic (interpreter chosen by shebang). Eliminates Claude token cost on empty polls for poll-driven agents (PR reviewers, inbox monitors, alert routers, RSS watchers).
- **Key Features**:
  - Contract: agent templates drop an executable `~/.trinity/pre-check` file with a shebang (`#!/usr/bin/env python3`, `#!/bin/bash`, …). Trinity execs it directly — no `python3` prefix, no language assumption. Stdout is the chat prompt; empty stdout + exit 0 = skip; non-zero exit = fail-open.
  - Backend endpoint: `POST /api/internal/agents/{name}/pre-check` (X-Internal-Secret gated) runs the script via `execute_command_in_container` — the same primitive used by `git_service.py` (persistent-state allowlist, #384 S3), `ssh_service.py`, `agent_service/terminal.py`, `adapters/message_router.py`, `routers/system_agent.py`, `routers/voice.py`.
  - Fail-open: script absent, non-zero exit, timeout, backend 5xx / malformed response → scheduler fires as usual. A broken pre-check never silently suppresses scheduled work.
  - Message override: non-empty stdout replaces `schedule.message` for that one invocation — lets the agent inject real work items (e.g. the PR list) into the chat prompt.
  - Schedule identity (#3966): the one agent-scoped hook gates every cron schedule on the agent, so the scheduler sends the firing schedule's `schedule_id` / `schedule_name` / `schedule_message` in the pre-check request body and the backend exports them to the hook as `TRINITY_SCHEDULE_ID` / `TRINITY_SCHEDULE_NAME` / `TRINITY_SCHEDULE_MESSAGE` (exec environment, not argv). Without them an agent with two schedules could not gate one without rewriting the other's task (#955). A bodyless request runs the hook as before.
  - Skip record: empty stdout writes a row to `schedule_executions` with `status='skipped'`, reason, and zero cost — visible in the Trinity UI alongside successful runs.
  - Manual triggers bypass pre-check entirely (explicit operator intent always fires).
  - Zero DB schema change (reuses existing `ExecutionStatus.SKIPPED` + `create_skipped_execution`).
  - **No new HTTP edge**: scheduler calls backend, backend `docker exec`s into agent. Topology stays "scheduler → backend → agent" (Invariant #11).
- **Test plan**: 13 unit tests covering backend-response translation (hook absent / non-zero exit / empty stdout / fire-with-message / 404 / 5xx / connection error / malformed JSON) + scheduler branch behaviors (skip, override, fail-open, manual-bypass). Full 162-test scheduler suite passes.
- **Root Cause**: No platform primitive for "deterministic gate before LLM invocation." Previously required per-template daemons backgrounded inside agent containers — invisible to Trinity UI, reimplemented per template, no skip metrics.

### 10.7 Per-Agent Execution Timeout (TIMEOUT-001)
- **Status**: ✅ Implemented (2026-03-12)
- **Requirement ID**: TIMEOUT-001
- **GitHub Issue**: #99
- **Description**: Configurable execution timeout per agent, consistent across all trigger methods
- **Key Features**:
  - `execution_timeout_seconds` column in `agent_ownership` (default 900s = 15 min)
  - All execution paths (task API, chat, scheduler, MCP, paid endpoints) use agent's timeout
  - Per-execution override still supported when explicitly provided
  - Slot TTL dynamically calculated as agent timeout + 5 min buffer
  - API: `GET/PUT /api/agents/{name}/timeout`
  - Validation: 60-7200s (1 min to 2 hours)
- **Flow**: `docs/memory/feature-flows/parallel-capacity.md` (updated), `docs/memory/feature-flows/task-execution-service.md` (updated)
- **Headless per-tool stall watchdog (#1369, 2026-06-29)**: the headless executor's
  per-tool stall watchdog (`headless_executor.py`) — which kills an execution when a
  `tool_use` has no `tool_result` for too long (introduced #970/#973 to bound a hung
  stdio MCP `tools/call`; reason-labeled `stall_no_output` by #1094) — is now (a)
  **scoped to `mcp__*` tools only** so legitimately long built-ins (`Bash`/`Read`/`Task`
  sub-agents, already bounded by `execution_timeout_seconds`) are never stall-killed, and
  (b) **operator-configurable** via `AGENT_TOOL_STALL_LIMIT_S` (default **1800s**, raised
  from the old flat 300s; `0`/negative = disabled, relying on the execution-timeout
  backstop). The value is read per-run inside the agent container and threaded from the
  backend env at create/recreate (`crud.py`/`lifecycle.py`) — creation-time like
  `AGENT_TMP_SIZE`, so existing agents pick up a change on **recreate**, not a plain
  restart. Tradeoff: a genuinely hung built-in (or a hang *inside* a `Task` sub-agent,
  which surfaces as an open `Task` in the parent log) now falls to the execution-timeout
  budget instead of the 300s kill. Superseded long-term by the pull/work-stealing model
  (#1081/#1083), which retires the watchdog entirely.

### 10.8 Persistent Task Backlog (BACKLOG-001)
- **Status**: ✅ Implemented (2026-04-13); internalized behind `CapacityManager` (#428, 2026-04-26)
- **Requirement ID**: BACKLOG-001
- **GitHub Issue**: #260, internalized by #428
- **Description**: Async `/task` requests that arrive at full parallel capacity spill into a durable SQLite-backed FIFO backlog instead of returning HTTP 429. Reached via the unified `CapacityManager.acquire(..., overflow_policy="queue_persistent", overflow_payload=...)` facade; queued items drain automatically when slots free via the manager's release-callback wiring; 60s `CapacityManager.run_maintenance()` tick expires stale rows and drains orphans after restart.
- **Key Features**:
  - New `QUEUED` value on `TaskExecutionStatus`; reuses `schedule_executions` with `queued_at` + `backlog_metadata` columns
  - Partial index `idx_executions_queued` for cheap O(log n) FIFO claim via atomic `UPDATE ... RETURNING`
  - Per-agent `max_backlog_depth` setting (default 50, validated 1-200)
  - True HTTP 429 only when the backlog is also full
  - Terminate-while-queued short-circuit (no container interaction)
  - Agent delete cascades to cancel queued rows
  - Frontend: amber `queued` badge in Tasks tab and Execution Detail
  - Identity captured at enqueue and replayed at drain (no re-auth, matches scheduler pattern)
- **Flow**: `docs/memory/feature-flows/persistent-task-backlog.md`

### 10.8.2 The Queue Wait Is Measurable and a Stuck Queue Alerts (#4257)
- **Status**: ✅ Implemented (2026-11-05); per-reason priority, leased monitor and the resend skip 2026-11-18 (#4635, #4636)
- **Requirement ID**: QUEUE-STALL-001
- **GitHub Issue**: #4257, #4635, #4636
- **Description**: An async `/task` on an idle pull pilot sat `queued` for hours and nothing in the product could say why — the claim NULLed `queued_at`, so the wait was unmeasurable, and every refusal on the claim path was silent. A queued row now carries its real wait, the caller's receipt explains it, and a head that stops moving raises one operator alert per agent.
- **Key Features**:
  - `queued_at` survives a claim; `release_claim_to_queued` coalesces it, so a released claim keeps its FIFO place. `requeue_expired_lease` still restamps, so "wait" means this attempt's wait. Readers filter on `status='queued'` — `queued_at IS NOT NULL` is **not** a queued predicate
  - Both queued receipts (async, and the sync backlog timeout) carry `queued_at`, `queue_position` and `wait_reason` ∈ `capacity` / `backlog_drain` / `agent_busy` / `worker_claim` / `conversation_busy`. `agent_busy` is reused from #3244 as a *value* in a new field, never as a `status`
  - `services/queue_stall_service.py` runs from `capacity_manager.run_maintenance` (the existing 60 s tick) and files one `dispatch_queue_stalled` platform alert per agent past the threshold. The alert ends itself when the head moves
  - Only the holder of the `queuestall:leader` Redis lease runs the monitor (#4635). The lease is renewed only after a tick that could read the queue and is released at shutdown. It **fails open**: with Redis unreadable every worker runs the monitor and the `uq_operator_queue_pending_subject` unique index is the backstop, because a monitor that goes dark with Redis is worse than a duplicated reading. The rest of the maintenance tick (expiry, drain, breaker backstop, `canary:drain_tick_at`) is not leased
  - Priority follows the wait (#4636). A busy wait — `capacity`, `agent_busy`, `conversation_busy` — files at **medium**, and its text says the wait is expected and what ends it; `worker_claim` and `backlog_drain` (room to run, nothing moves) file at **high**. A later reading whose priority is higher than the pending row's rewrites that row's priority, title and text; a same-or-lower reading only counts (#3254). An unreadable concurrency cap or an expired lease never reads as busy
  - On a pilot whose oldest queued row waits on its own conversation (#2843), the monitor also measures the oldest row a worker could claim — the claim's own rule, as canary B-02 does. Past the threshold, the alert names that row with the pool's reason, so a dead or refusing pool behind a busy conversation still files at high
  - One tick makes a bounded number of reads (#4635): the queue heads in one grouped statement (one row per agent comes back; the database still counts every queued row), the kind's pending rows in one filtered read (no 1,000-row window), and each per-agent fact — cap, leases, running conversations, slot meter, worker liveness — in one batched read
  - `queue_stall_alert_minutes`: admin-only, default 30, range 5–1440, named 400 outside it; dedicated `GET/PUT /api/settings/queue-stall-alert-minutes` and a 422 pointer from the generic `/{key}` PUT. No migration (`system_settings` row)
  - Worker side: a non-200 claim is warned once per status per process instead of being read as "queue empty"; in-loop delivery is bounded to 90 s or the lease, whichever is shorter, with the envelope already on disk and a 60 s resend tick to finish it — a parked worker no longer looks alive and claims nothing. The resend tick and the boot sweep skip a terminal the worker is still delivering itself, so a refused credential's retry instruction (#3487) is never pre-empted by a resend that cannot follow one; the sweep deletes a file only if it is still the file it sent (#4635)
  - The push stall verdict reads the live slot meter (`SlotService.active_slot_counts`, one pipelined ZCARD per push agent), never an assumption: a full meter on a long turn is `capacity`, an expected wait, not a drain the backend owes
  - The `/next-task` claim-denied counter is gated on the caller's own validated agent key and a shape-checked name — the 403 branch is reached before any credential is read, so the refusal alone authorizes nothing
- **Not included**: `GET /api/executions/{id}` and the MCP `get_execution_result` read surface do not yet carry the three fields; they reach MCP callers on the dispatch receipt only.
- **Known gaps** (#4257): the pool is judged against the database cap, not the container's pool (canary B-02 reads the container), so after a cap change without a recreate the two can differ; an alert filed at high before #4636 stays high until its episode ends (the rule only moves up); the title's "waited N min" is the first reading's, because a re-reading keeps the row's text.

### 10.8.1 Fleet-Wide Parallel-Capacity Ceiling (#506)
- **Status**: ✅ Implemented (2026-06-29)
- **GitHub Issue**: #506
- **Description**: Two-tier model for per-agent `max_parallel_tasks` (CAPACITY-001). An
  **admin** sets a fleet-wide **ceiling** (`max_parallel_tasks_ceiling`, default 10, range
  1–32); **owners** pick a per-agent value within that ceiling. Closes the gap where the
  per-agent write validated against a hardcoded `10`, letting one owner saturate the host,
  and the value was not deployment-tunable (small VPS vs large box). The ceiling is stored in
  the generic `system_settings` key/value store — **no DB migration** (no `migrations.py` /
  Alembic entry).
- **Key Features**:
  - Admin endpoints `GET/PUT /api/settings/max-parallel-tasks-ceiling` (range-validated 1–32,
    admin-only, audit-logged). The generic catch-all `PUT /{key}` is **blocked** for this key
    (422 → dedicated route) so the range can't be bypassed.
  - Per-agent `PUT /api/agents/{name}/capacity` validates against the live ceiling, not a
    constant. The GET response returns `max_parallel_tasks` (stored), `ceiling`, and
    `effective_max_parallel_tasks` = `min(stored, ceiling)`; `available_slots` is computed from
    the effective value.
  - **Runtime clamp (clamp-on-use, never rewrite stored)**: the `CapacityManager` facade
    (`acquire` / `get_slot_state` / `get_all_states`) clamps the cap to the ceiling — covering
    chat ×3, `task_execution_service`, the dashboard, and any future facade reader — plus the
    two genuine facade-bypasses (`backlog_service` drain, `agent_call_limiter`). The getter is
    fail-open (a settings-read failure defaults to 10 rather than crashing dispatch) and
    read-side range-clamps a stray out-of-range stored value into `[1,32]` (defense-in-depth: a
    `0` can't fail-close the fleet, a `999` can't defeat the host cap); no
    per-process cache (backend runs `--workers 2`), so a lowered ceiling applies instantly and
    consistently across workers.
  - Canary B-02 (no-queued-without-slots-full) compares slot count against the **effective**
    cap so a lowered ceiling doesn't false-fire; S-02 (no overbooking) intentionally keeps the
    stored cap as a valid upper bound.
  - Owner UI: per-agent "Parallel Capacity" card in the agent Settings tab (input bounded by
    the ceiling, shows `active/effective`, warns when stored > ceiling). Admin UI: "Fleet
    Capacity" section in Settings → General.
- **Known limitation**: `agent_call_limiter` caches its per-agent semaphore cap at first
  access and never re-reads it — a *live* agent's semaphore does not shrink when the ceiling
  (or its own `max_parallel_tasks`) drops until process restart. Pre-existing behavior for
  per-agent edits, not a regression; new agents get the clamped cap immediately. Semaphore
  resize is out of scope.

### 10.9 Business Task Validation (VALIDATE-001)
- **Status**: ✅ Implemented (2026-04-14)
- **Requirement ID**: VALIDATE-001
- **GitHub Issue**: #294
- **Description**: Post-execution validation phase that runs a clean-context Claude session with auditor framing to verify business task completion. Separates technical success (Claude ran without errors) from business success (intended work was done).
- **Key Features**:
  - Per-schedule `validation_enabled`, `validation_prompt`, `validation_timeout_seconds` config
  - `business_status` field on executions: `pending_validation`, `validated`, `failed_validation`, `validation_unavailable`, `not_validated_caller_access`, `skipped`
  - A run that carried the access of the person who started it (a reviewed Run now, `requirements/auth.md`) is not validated: no validation turn and no referee; recorded `not_validated_caller_access`
  - #2959: a run with an empty response is recorded `validation_unavailable` before any validator is spawned — it never files the "Validation Failed" alert and can never count as a PASS. The validator always sees the run: a custom `validation_prompt` is framed with the task + response, and an over-long response keeps its tail (16,000-char window, last 12,000 kept)
  - Linked validation execution records via `validates_execution_id` / `validation_execution_id`
  - Default auditor prompt with explicit framing and JSON response format
  - Fallback text inference when JSON parsing fails
  - Operator queue notification on validation failure
- **Flow**: `docs/memory/feature-flows/business-validation.md`

### 10.10 Idempotency Keys at Trigger Boundaries (RELIABILITY-006)
- **Status**: ✅ Implemented (2026-06-02)
- **Requirement ID**: RELIABILITY-006
- **GitHub Issue**: #525
- **Description**: An `Idempotency-Key` contract at every execution-creating trigger boundary. The same key within a 24h window produces exactly one execution; duplicates short-circuit with the original result (`HTTP 200/202 + X-Idempotent-Replay: true`) instead of dispatching a second execution. Closes the producer-boundary dedup gap that the unified funnel made more acute — webhook re-deliveries, MCP client retries, and scheduler→backend network blips no longer create phantom executions.
- **Key Features**:
  - New `idempotency_keys` table — `PRIMARY KEY (scope, idempotency_key)` gives the atomic claim; `(execution_id, status, response_snapshot, created_at)` carry the replay payload. Cross-process safe (uvicorn workers + standalone scheduler share one DB file).
  - Enforcement at each **router boundary** (not solely the service) because sync `/chat` runs an inline path and `/api/webhooks/{token}` creates no execution: `/chat`, `/task` (async+sync, self-task), `/api/internal/execute-task`, `/api/webhooks/{token}`, `/api/agents/{name}/fan-out`.
  - Webhook auto-derives a key from `(token, body_hash)` when none supplied — covers naive senders that retry without idempotency awareness.
  - Scheduler sends a deterministic `Idempotency-Key: sched:{execution_id}` so a transient backend 5xx + resend resolves to the same key; intentional #271 retries (fresh execution_id) are not suppressed.
  - MCP `chat_with_agent` / `fan_out` forward a deterministic key over the call args so a transport retry dedupes.
  - Header is OPTIONAL on chat/task/MCP (absent → no dedup, full back-compat); upfront at-capacity rejections release the claim so the caller can retry; in-flight duplicate → 409.
  - Audit event `idempotent_replay` on every replay (duplicate-storms observable); 24h TTL purge folded into the cleanup-service retention sweep.
  - **A dispatch receipt is replayed only while its run can still succeed (#3245).** On `/chat` and `/task`, a stored receipt (`async_mode: true`, status `accepted` / `queued` / `queued_timeout`) whose execution ended `failed`, `cancelled` or `skipped`, or whose execution row is gone, is not replayed: an identical request dispatches a new run under the same key. **Exception:** a `failed` run whose error starts `lease_expired:` (the slot reaper's mark, written when no result arrived before the slot TTL) may still report success, so it keeps replaying until the agent's execution timeout + 5 min after the failure, then goes fresh. Carve-outs: a gated skill's approval record answers before the receipt is checked; `sched:` keys (the scheduler's own) are never reclaimed; non-receipt snapshots (sync results) replay as before. Concurrency: identical retries that observe the same dead run start one new run (compare-and-delete on the stored execution id), barring a dedupe-layer failure. Effects can repeat across attempts — effect dedupe is per execution, and a new attempt has a new execution id. The MCP client marks a replayed receipt `idempotent_replay: true`.
- **Architectural Invariant**: #18 — every new trigger type must accept an `Idempotency-Key` before merge.

#### 10.10.1 Effect-Scoped Idempotency for Outbound Side Effects
- **Status**: ✅ Implemented (2026-06-23)
- **GitHub Issue**: #1084
- **Description**: Extends RELIABILITY-006 past the trigger boundary to the **sink**. Trigger-boundary dedup stops a re-POSTed `/chat`/webhook from creating a *second execution*, but it does not reach an agent's individual outbound tool calls — so a re-delivered turn (the at-least-once semantics pull-mode / work-stealing will introduce, Epic #1045/#1081) re-emits the same side effect (re-sends a message, places a second call, re-mints a share, double-charges a payment). The same `services/idempotency_service.py` adds a per-sink guard enforced at the action, per resolved action identity. **No schema/migration change** — reuses the `idempotency_keys` table and the 24h TTL (already exceeds the lease window).
- **Key Features**:
  - New `effect_guard(effect_type, identifying_args, *, execution_id, agent_name, dedup_label, payment_request_id)` async context manager over the existing `begin`/`complete`/`fail` lifecycle.
  - Two scopes: `effect:{execution_id}` for messages/voip/share_file (after `resolve_and_validate_execution` confirms the execution belongs to the agent — generalizes MEM-001); `payment:{agent_request_id}` for Nevermined settles (a Nevermined observability id, **not** a provider exactly-once token — the local guard enforces at-most-once per id; the cross-id settle rules are #1408, `security.md` §20.12).
  - Key = `{effect_type}:sha256(execution_id ∥ effect_type ∥ resolved_identifying_args ∥ dedup_label)` over **resolved, immutable** identity only (recipient/channel/account/filename) — **never** the LLM-generated body (non-deterministic across a re-run → would defeat dedup). `dedup_label` lets an agent intentionally repeat an effect to the same target in one turn.
  - `in_flight ≠ completed`: a completed replay returns the stored sanitized snapshot (no re-emit); an in-flight replay raises `EffectInProgressError` → router **409** (never a silent skip-and-succeed).
  - Wired sinks: `proactive_message_service.send_message`, `voip_service.place_outbound_call`, `agent_shared_files_service.create_share`, `nevermined_payment_service.settle_payment_once`. MCP `execution_id` + `dedup_label` params on `send_message`/`call_user`/`share_file` (Invariant #13); **fail-open when absent** (safe today — pull-mode re-delivery is OFF).
- **Pull-mode gate**: turning pull-mode default-ON for any side-effect-bearing agent additionally REQUIRES (a) trusted runtime injection of `execution_id` and (b) fail-closed-when-absent — a **BLOCKING prerequisite** on Epic #1045/#1081 (documented on `dispatch_async_eligible`). git push is idempotent-by-construction and needs no key. *(Reframed in `TARGET_ARCHITECTURE.md` v2: gating is **per-effect, not per-agent** — read-only + reversible + confined-irreversible effects default on; only irreversible-un-confineable effects gate via the async operator queue (#1402). `effect_guard` becomes the reversible/backend-sink slice; retry-with-prior-trace (#1401) is the general recovery.)*
- **Flow**: `docs/memory/feature-flows/effect-idempotency.md`

### 10.11 Dispatch Circuit Breaker (RELIABILITY-007)
- **Status**: ✅ Implemented (2026-05-30); default-OFF opt-in canary
- **Requirement ID**: RELIABILITY-007
- **GitHub Issue**: #526
- **Description**: Per-agent **producer-side** circuit breaker at the dispatch layer. When an agent is *auth-dead* (reachable but answering HTTP 503 → execution `error_code == AUTH`), the breaker fast-fails NEW executions with HTTP 503 instead of poisoning the persistent backlog with doomed tasks, fails the doomed backlog immediately, and self-heals via a half-open probe. Distinct from and namespace-isolated from the transport-reachability breaker (#631) — the two never contaminate each other's counter.
- **Key Features**:
  - New `services/dispatch_breaker.py` — consecutive-failure state machine (`closed → open → half-open(probe) → closed`) in Redis `agent:dispatch:{name}` via atomic Lua (threshold 3, base cooldown 30s → 300s exponential backoff, one-probe-at-a-time `SET NX EX` lock); fail-open on Redis down, never raises
  - **AUTH-only counting** (D10): TIMEOUT / AGENT_ERROR never count, to avoid false trips on long/bad-prompt tasks
  - **No-enqueue invariant** (D2 + F1): `CapacityManager.acquire(breaker_enabled=…)` raises `CircuitOpen` *before* the overflow branch; a half-open probe is admitted only into a free slot (never enqueued) so the invariant spans the half-open window
  - Drain-on-trip: `task_execution_service` records outcomes at the terminals and on `→open` backgrounds `db.fail_queued_for_agent` (QUEUED→FAILED) + clear in-memory queue + audit; 60s `run_maintenance` breaker-aware backstop re-fails still-open-breaker backlog if an inline drain is lost (~60s worst case, not 24h)
  - Shared Redis plumbing extracted to top-level `redis_breaker_util.py` (fail-open client, Lua `ScriptCache`, decode helpers) reused by both breakers
  - Per-agent `agent_ownership.circuit_breaker_enabled` opt-in column (default OFF) + global `DISPATCH_BREAKER_ENABLED` env master switch — both must be on to engage
  - Operator API: `GET/PUT /api/agents/{name}/circuit-breaker` (read = authorized, config = owner-only + audit); `reset` (admin) clears BOTH breakers; unified block embedded in `GET /api/agents/{name}` and agent-health detail; `circuit_breakers` field on `/api/agents/slots` (pipelined HGETALL, no SCAN)
  - Frontend: distinct ⚡ "circuit open" danger badge in `AgentHeader` (detail page) and `AgentNode` (dashboard graph)
  - Exposes `record_failure("missed_heartbeat")` as the #307 heartbeat seam
- **Flow**: `docs/memory/feature-flows/dispatch-circuit-breaker.md`, `docs/memory/feature-flows/capacity-management.md`, `docs/memory/feature-flows/task-execution-service.md`

### 10.11.1 Correlated-Failure / Thundering-Herd Controls (#1085)
- **Status**: ✅ Implemented (2026-06-28); backend controls default-OFF behind one master flag, agent-side jitter ships unflagged
- **GitHub Issue**: #1085
- **Description**: Make the live #1083 fire-and-forget re-delivery path safe at fleet scale — a backend restart re-sends ~N persisted terminal envelopes plus in-flight callback retries, hammering the result-callback endpoint in lockstep. Adds **jittered re-poll/reconnect**, **per-agent + fleet-wide re-delivery rate caps**, and a **shared-cause pause** that halts re-delivery for the whole fleet on a common fault (Claude-API outage, expired platform key, a bad skill pushed fleet-wide). Built as reusable primitives that the future pull-mode re-delivery (Epic #1045/#1081) consumes unchanged. Everything is **fail-open**; **no DB schema change** (all state is Redis).
- **Key Features**:
  - **Jitter (agent-side, unflagged)** — `result_callback._deliver` uses decorrelated jitter (`min(cap, uniform(base, prev*3))`, AWS pattern) and honors a server `Retry-After` as a floor; `resend_pending_results` adds a one-shot initial-jitter (≤60s) + per-envelope jitter so a restart smears the t≈0 sweep burst; `main.py` capacity-loop period jittered so replicas don't realign. Jitter helper duplicated agent-side, not vendored (Invariant #5 governs mirrored contracts, not utility math)
  - **Re-delivery rate caps (backend)** — callback endpoint gates on `services/rate_limiter.check` keys `redelivery:fleet` (≈10/s) + `redelivery:agent:{name}`; over-limit → **503 + Retry-After** (not 429 — 503 stays retryable, so a throttled callback is never dropped: startup sweep + lease reaper backstop)
  - **Shared-cause pause** (`services/redelivery_governor.py`) — records AUTH/BILLING terminals on the CAS-`won` branch in `apply_result` (no replay double-count) into a Redis ZSET counting **distinct agents** (one crash-looper can't arm it); at `≥ CORRELATED_FAILURE_THRESHOLD` distinct agents sets a TTL'd `governor:pause` (auto-expiry, no explicit unpause). Three flag-gated read points: callback endpoint (503), lease reaper hold-off (keeps async rows RUNNING), capacity drain hold-off (keeps 24h `expire_stale`)
  - **BILLING populated** — `result_callback._STATUS_MAP` maps agent `429 → ("billing","rate_limit")` (enum existed but was never set) so a fleet-wide Claude-API 429 storm arms the detector alongside AUTH; `terminal_reason` stays `rate_limit` (cancel-relabel guard unaffected)
  - **Config** (all in `config.py`): `REDELIVERY_GOVERNOR_ENABLED` (master, default false), `REDELIVERY_FLEET_LIMIT`/`_WINDOW_SECONDS` (600/60), `REDELIVERY_AGENT_LIMIT`/`_WINDOW_SECONDS` (20/60), `CORRELATED_FAILURE_THRESHOLD` (20), `CORRELATED_FAILURE_WINDOW_SECONDS` (120), `CORRELATED_PAUSE_TTL_SECONDS` (300, < lease window), `REDELIVERY_PAUSE_RETRY_AFTER_SECONDS` (30). Surfaced as `redelivery_governor_enabled` in `GET /api/settings/feature-flags` for soak observability
- **Flow**: `docs/memory/feature-flows/redelivery-governor.md`

### 10.12 Unified Executions Dashboard (EXEC-022)
- **Status**: ✅ Implemented (2026-05-15)
- **Requirement ID**: EXEC-022
- **GitHub Issue**: #18
- **Description**: Fleet-level execution history dashboard giving operators a single view across all agent task runs, with filtering, live stat cards, and real-time updates.
- **Key Features**:
  - `GET /api/executions` — paginated execution list (status/trigger/hours/agent/search filters, offset pagination, LIMIT 50)
  - `GET /api/executions/stats` — single-pass conditional aggregation: total, success_count, failed_count, total_cost (windowed by `hours`), running_count and queued_count (always live)
  - Access control: admins see all agents, non-admins see only accessible agents via shared `accessible_agent_names()` helper
  - Frontend `/executions` page: 4 stat cards, running-now strip, filter bar, load-more list with per-row status tints and stop/navigate actions
  - NavBar running-count badge (yellow when >0)
  - Pinia store with 30s polling + `agent_activity` WebSocket refresh guard
- **Flow**: `docs/memory/feature-flows/executions-dashboard.md`

### 10.13 Pull-Mode Re-Delivery Cap & Async Operator Human-Gate (#1402)
- **Status**: ✅ Implemented — cap/park mechanism shipped 2026-07-12 (#1550, Phase 3); async-contract surface shipped 2026-07-15 (#1402)
- **GitHub Issue**: #1402 (sub of #1081); companion #1401 (recovery trace); pull-path prompt delivery was #1629 (fixed in #1633, merged to dev — see below)
- **Description**: Under pull/work-stealing (#1081), lease-expiry re-delivery re-runs failed turns. Two cases must escalate to a human instead of looping: a **poison task** that fails every re-delivery, and an **irreversible-and-un-confineable effect** the platform cannot make safe (agent's own keys / `gh` / `curl` — no confined Trinity tool in the path). Both land in the **asynchronous operator queue** (OPS-001). There are **no synchronous user gates**: a turn that needs a human parks a request and ENDS — it never holds a worker waiting on a person.
- **Re-delivery cap (mechanism — shipped Phase 3)**:
  - `schedule_executions.redelivery_count` + fleet-wide `MAX_REDELIVERY` (env, default 3); distinct from #678's `retry_count` (reader-race auto-retry).
  - Under the cap the lease reaper re-queues the SAME row (`execution_id` preserved — effect_guard #1084 and idempotency #525 are execution_id-scoped); at the cap it poison-parks: operator alert FIRST (`platform_alerts.observe`, subject `poison:{execution_id}`: one pending row per execution that never expires and only a person ends; a failed write parks nothing and the next pass retries), then CAS-FAILs the row (`poison_lease` tag) — never silently dropped.
  - **Counter semantics: raw attempts, NO reset-on-progress.** Partial progress is invisible to the platform (the #548/#333 trace-fidelity gap), and resetting on apparent progress would let an intermittently-progressing poison task loop forever. Re-litigating requires new trace-fidelity evidence, not a config change.
  - Per-agent cap override: **deferred** (seam documented in `lease_reaper_service.get_max_redelivery`). Design note: a per-agent cap of 0 is the only *deterministic platform-side* park-first lever for effect-bearing pilot agents — every lease expiry escalates straight to a human (tradeoff: every transient crash becomes an operator interrupt). Record kept so the future pilot decision isn't re-derived.
- **Async human-gate contract (AUTHORED CONTRACT, NOT ENFORCEMENT)**: the platform cannot intercept un-confineable effects by definition; the lever is the contract surfaced to agents in the platform system prompt (`platform_prompt_service.PLATFORM_INSTRUCTIONS` → Operator Communication) and `docs/TRINITY_COMPATIBLE_AGENT_GUIDE.md`:
  - **Fire-and-park, never block-and-wait**: park the request → end the turn → process `responded` items at the start of a later turn. Task-mode guidance (`_mode_guidance`) carries an explicit carve-out so "execute to completion, don't ask questions" doesn't contradict parking.
  - **Ask before irreversible actions**: payments, messages/emails through the agent's own credentials, public posts, destructive deletions — park an `approval` first when uncertain; do reversible parts first, gate only the irreversible step.
  - **Collision-safe request ids**: derived from the current execution id (`approval-{execution_id}-{slug}`) — execution-id derivation makes re-parks under re-delivery idempotent. Cross-agent uniqueness is now enforced platform-side (#1631, shipped): `operator_queue.id` is a platform-minted uuid and the agent's string moves to a surrogate `request_id` column with `UNIQUE(agent_name, request_id)`, so two agents reusing the same id no longer collide (previously `operator_queue.id` was a global PK with `on_conflict_do_nothing` that silently swallowed the loser).
  - **No-next-turn limitation (documented, not solved)**: responses are written back to the agent's queue file within ~5s but are processed only at a future turn; an agent with no schedule/heartbeat must include resume instructions in the request. The respond→re-trigger dispatch path is a deferred follow-up (#1630). Recommended `expires_at`; an `expired` flip means "not approved — do not proceed".
  - The gate is **honor-system** — a compliance/recovery contract and audit trail, not a security boundary (the agent writes and reads its own queue file). Rails needing a hard guarantee use confined Trinity-owned tools (#1408) or stay human-operated.
- **Still blocking pull default-on for effect-bearing agents** (closing #1402 does NOT green-light it): trace fidelity #548/#333; #1401 `prior_trace` injection (claim-response field reserved, unwired); fail-closed `execution_id` injection (§10.10.1 gate); operator-queue flooding caps (#1632 — the approval channel has no rate limit or size caps).
- **No longer blocking**: pull-path platform-prompt delivery + re-delivery banner — #1629, fixed by #1633 (`services/pull_coordination_service.py` composes the platform prompt on the claim path, fail-open). The issue stays open until the next release cut per the SDLC; the code is on dev, so pull-claimed turns DO receive this contract.
- **Flow**: `docs/memory/feature-flows/operating-room.md` (queue protocol + poison-park); `docs/memory/feature-flows/cleanup-service.md` (reaper scheduling)

### 10.14 Agent Self-Reminders (#1296)
- **Status**: ✅ Implemented — #1296 (P2, theme-devex)
- **GitHub Issue**: #1296 (sub of Epic #1045 "Agent Infrastructure")
- **Description**: While running, an agent schedules a **one-shot, future re-invocation of itself** with a message it picks ("remind me to check this PR in 2h", "follow up tomorrow 9am"). The time-deferred sibling of `run_agent_loop` (§38): a loop runs iterations back-to-back *now*; a reminder fires *once, later*. When the timer fires, Trinity dispatches a **normal execution of that same agent** carrying the reminder message, through the standard `capacity_manager` admit/slot path (shares the agent's `max_parallel_tasks` budget, exactly like loops), with `triggered_by="reminder"`. The agent can **list** pending reminders and **cancel** one before it fires.
- **Storage**: dedicated durable `agent_reminders` table (NOT an overload of the cron `agent_schedules` table, whose every consumer assumes a NOT-NULL cron). Reminder executions still land in `schedule_executions` (via the standard dispatch), so Executions/Overview visibility is preserved regardless of storage. 5-state machine: `pending → firing → fired` (delivered), `firing → pending` (transient-failure release for retry), `firing → failed` (bounded-attempts terminal), `pending → cancelled`.
- **Fire home = the standalone `src/scheduler/` container** (single-instance), NOT the `--workers 2` backend (an in-backend timer would double-fire without a leader lock). One-shot APScheduler `DateTrigger` per pending reminder, armed from the DB (near-clone of the RETRY-001 machinery). Discovery: boot recovery (`initialize()` reconcile after `_recover_pending_retries`) + the 60s sync-loop reconcile (`_reconcile_reminders`, its **own** try/except independent of the cron-sync try).
- **AC #1 (create)**: via an agent-scoped MCP key, schedule a one-shot self-reminder with **either** `fire_at` (absolute ISO) **XOR** `delay_seconds` (relative) + a message.
- **AC #2 (fire)**: dispatch a normal execution of the same agent through `capacity_manager` admit/slot (no parallel dispatch path); `triggered_by="reminder"` reflected on the execution row, in the Overview "Reminders" bucket, the fleet Executions `?triggered_by=` filter, and the FAILED-alert classification.
- **AC #3 (durable)**: survives a backend/scheduler restart and still fires (or is deterministically reconciled when past-due). Delivery is **at-least-once, bounded, observable**: the `firing` intermediate makes the fire atomic (single-fire) while letting a fire that did NOT land (backend warmup 503, connection failure, crash mid-fire) be retried by the reconcile, bounded at `MAX_REMINDER_FIRE_ATTEMPTS` (default 3) → terminal `failed`. A dispatch TimeoutException is treated as **outcome-unknown → assume-dispatched** (`firing→fired`, execution row NOT force-FAILED — let the poll finalize) to avoid a double-execution on the common "backend slow, task ran" case; only a clean pre-start failure (non-200 / connection error) marks the attempt FAILED (status-guarded) and retries.
- **AC #4 (list/cancel)**: `GET .../reminders` (default `?status=pending`) and `POST .../reminders/{id}/cancel` (CAS `pending → cancelled`, tenant-scoped by `agent_name`; already-cancelled → 200 no-op; fired → 409; foreign id → uniform 404). Reminders follow their setter (`owner_id`): the agent's owner and an admin list and cancel every reminder of the agent; a person the agent is shared with lists and cancels the reminders they set, and any other id is the 404 of an unknown one. The list's 100-row limit counts the caller's own rows.
- **AC #5 (self-only auth)**: an agent-scoped key may set/list/cancel reminders **only for itself** — the exact reports self-gate (`current_user.agent_name == name`) on top of `AuthorizedAgent`; a sibling agent the owner shares → 403. In a turn that may set a reminder it works with every reminder of the agent; in any other turn with the reminders of the person the turn is for, none when it is for no one person (`reminder_row_scope`; its reads of runs are the person's in a member's and a delegated turn too, which may set a reminder). Connector-scoped callers are rejected (`_reject_connector_principal` + off the connector allowlist — reminders schedule future budget-consuming executions, which a consumption-only connector key must not). Ephemeral/ghost keys are 403'd (reminders deliberately OUT of the #69 ghost-key fence — a pending reminder can outlive a discarded ghost).
- **AC #6 (idempotency)**: create accepts `Idempotency-Key` (Invariant #18); absent → the backend auto-derives a key over the **raw input** (`agent_name`, `message`, and the literal `delay_seconds=N`/`fire_at=<string>` spec, NOT the resolved instant — else a `delay_seconds` retry resolves a different instant each call and defeats dedup). A request is matched with the caller's own earlier ones: the same request from two people sets two reminders. The owner, an admin and the agent share one derived-key scope. Terminal (`cancelled`/`fired`) stored rows are **excluded from replay** so a cancel-then-recreate-identical yields a fresh pending reminder. The fire boundary is idempotency-keyed for free via `sched:{execution_id}`.
- **AC #7 (abuse bounds)**, env-tunable, enforced at create: `MAX_PENDING_REMINDERS_PER_AGENT` (default 25 → 429 on a real pending count), a **durable** `MAX_REMINDERS_PER_AGENT_PER_DAY` (default 100 → 429, the non-fail-open backstop against self-perpetuation since a reminder can itself call `set_reminder`), `REMINDER_MIN_DELAY_SECONDS` (default 60, ≥ the 60s reload interval so a reminder can be armed before it is due), `REMINDER_MAX_DELAY_SECONDS` (default 30 days, < the 180-day soft-delete name reservation), `REMINDER_MESSAGE_MAX_CHARS` (default 4000), a per-agent create rate-limit (`agent_reminder:{name}`, fail-open flood guard), and a **timeout clamp to the agent cap** (the #929 primitive → 400 if above, so a reminder can't hold a slot past the operator-set `execution_timeout_seconds`).
- **Autonomy hold**: `get_active_reminders` filters `autonomy_enabled=1` AND `deleted_at IS NULL` — disabling an agent's autonomy holds its pending reminders (they resume, past-due-fire, when re-enabled); a soft-deleted/renamed agent's reminders follow via the `AGENT_REFS` cascade (CASCADE policy → wiped on purge, re-keyed on rename).
- **Retention**: `agent_reminders_retention_days` (default 90, `0` = off) — the cleanup sweep DELETEs terminal (`fired`/`cancelled`/`failed`) rows past the window (`pending`/`firing` never deleted), chunked, gated through the #1644 blast-radius guard; registered in `RETENTION_OPS_KEYS`, surfaced read-only at `GET /api/settings/retention`. #1638 floor discipline: the default is the wide/safe value.
- **Flow**: `docs/memory/feature-flows/agent-self-reminders.md`

### 10.15 CAS-Won Terminal Owns the Activity Close (#1804)
- **Status**: ✅ Implemented (2026-07-28, Issue #1804)
- **GitHub Issue**: #1804 (sub of Epic #1259); prior single-producer patches #45, #767, #1332
- **Description**: Closing an execution's paired `agent_activities` dispatch row is part of the
  **terminal-write contract**, not a property of whoever happens to hold the `activity_id` local.
  Before this, only the dispatching coroutine closed the activity, and only when it won the CAS —
  so every recovery writer (watchdog, startup recovery, both bulk sweeps, both backend-shutdown
  `CancelledError` handlers, the lease reaper, the pull sink) wrote the execution terminal and
  walked away. The row stayed `activity_state='started'` (Timeline rendered the agent as still
  working) until the generic 120-minute backstop closed it with a fabricated
  `duration_ms = now − started_at` — a 15-minute run permanently recorded as a ~120-minute failure.
- **The contract**: *every writer that wins a terminal CAS on `schedule_executions` closes the
  paired dispatch activity.* The 120-minute `mark_stale_activities_failed` sweep is a **backstop
  for the unclaimed**, not the primary closer (and #429 deletes it — a per-site patch would leave
  no owner).
- **One owner**: `activity_service.close_execution_activity(execution_id, terminal_status, …)`
  (+ the sync `spawn_close_execution_activity` wrapper for the synchronous pull sink), mirroring
  `event_dispatch_service.spawn_task_terminal_event` (#1578). It maps the terminal via the shared
  `models.activity_state_for_terminal` (#1332 — never a second mapping), delegates to
  `activity_service.complete_activity` so the `agent_activity` WebSocket broadcast survives, and is
  **fail-open**: it can never affect an already-committed terminal write.
- **The close is itself a CAS** (`db.complete_activity` → `ActivityCloseOutcome`
  `UPDATED | ALREADY_CLOSED | NOT_FOUND`). Making a second closer *safe* is what makes "the CAS
  winner owns it" true — you cannot guarantee only one writer tries. The activity predicate
  **mirrors** the execution predicate (`db/schedules/executions.py`) rather than inventing a
  stricter one:
  - incoming COMPLETED (from SUCCESS) → `activity_state IN ('started','failed')` — an authoritative close
    MAY upgrade a provisional FAILED (the #1083 late-SUCCESS-after-lease-expiry path);
  - incoming CANCELLED / FAILED → `activity_state = 'started'` — nothing overwrites an
    authoritative close, so a double close never clobbers `completed_at`/`duration_ms`/`error`.
  The **lookup** is widened to agree with the write: an authoritative terminal searches
  `started|failed`, a provisional terminal searches `started` only. A lookup narrower than the CAS
  makes the whole fix inert.
- **Split by cardinality**: single-row recovery paths use the per-row helper (WS broadcast
  preserved); the two bulk sweeps use `db.close_open_activities_for_executions` — one transaction,
  no per-row WebSocket, driven by the `collect_failed` rows #1714 already collects (no new query).
  A WS herd during post-outage recovery is exactly what #1085 exists to prevent.
- **Observability**: `CleanupReport.activities_closed_on_recovery`. Post-merge signal —
  `stale_activities` trends to ~0 while `activities_closed_on_recovery` picks up the volume;
  a non-zero `stale_activities` means a producer is still unowned.
- **Guard**: `tests/unit/test_1804_terminal_activity_parity.py` is anchored on **terminal writes**
  (`update_execution_status` / `mark_execution_failed_by_watchdog` / `fail_stale_slot_execution`),
  not on completion-event emission — the emit set is a strict subset (both shutdown handlers write
  a terminal and emit nothing), which is how those two writers hid from review.
- **Flow**: `docs/memory/feature-flows/activity-stream.md`,
  `docs/memory/feature-flows/task-execution-service.md`

### 10.15.1 Unmeasurable Durations Are NULL (#2434)
- **Status**: ✅ Implemented (2026-09-07, Issue #2434); amends §10.15
- **GitHub Issue**: #2434; recurrence chain #1832 (low end) → #2243 (high end, in CI) → #2434 (high end, in production)
- **Description**: `duration_ms` is a SQLAlchemy `Integer` (PostgreSQL `int4`, ceiling `2^31−1` ms =
  **24.855 days**). The §10.15 backstop and every watchdog sweep closed a stale row with a
  **fabricated** `duration_ms = now − started_at`. Past 24.8 days that `UPDATE` raises
  `psycopg2.errors.NumericValueOutOfRange`. **The blast radius is the transaction, not the row**:
  each sweep runs its SELECT *and* its whole per-row UPDATE loop inside one
  `with get_engine().begin() as conn:`, so on PostgreSQL the first overflow aborts the transaction,
  every later `conn.execute` raises `InFailedSqlTransaction`, and `begin()` rolls back rows already
  updated in that batch. While one ≥24.8-day row exists, **no stale execution and no stale activity
  anywhere in the fleet is ever closed**, every cycle, forever — and each sweep reports itself
  complete (`recovered=0 … errors=1`) because `cleanup_service` catches, logs and returns a falsy
  value. #2216's restore path leads straight here: an instance restored from a backup older than
  24.8 days lands wedged on first boot. Invisible in CI because **SQLite does not enforce INTEGER
  width** — the same code path succeeds on an 8-byte int.
- **The rule**: *a duration nobody measured is `NULL`, never a number.*
  - **Fabrication sites write `NULL` unconditionally** — the sweep is inventing the end time, so
    there is no measurement to record at any magnitude. `db/schedules/cleanup.py`
    (`mark_stale_executions_failed`, `mark_no_session_executions_failed`,
    `fail_stale_slot_execution`, `mark_execution_failed_by_watchdog`) and `db/activities.py`
    (`close_open_activities_for_executions`, `mark_stale_activities_failed`). Deliberately **one
    rule, not a magnitude-dependent two**: *all* swept rows now record NULL, not only overflowing
    ones. The weakest case is `mark_no_session_executions_failed`, whose ~60 s lifetime is arguably
    real; it is included for uniformity and that is recorded rather than glossed.
  - **Measured writers route through one representability helper**,
    `utils/helpers.py::duration_ms_between(started_at, completed_at)` — `max(0, …)` at the low end
    (#1832, unchanged) and `None` above the int4 ceiling, where a value that large means
    `started_at` is stale or corrupt, not that the work ran that long. Applied at
    `db/schedules/executions.py::update_execution_status`, `db/activities.py::complete_activity`,
    and both `src/scheduler/database.py` finalizers. The helper takes both datetimes as parameters
    and never calls `now()` — the backend passes **aware** datetimes and the scheduler **naive**
    ones, and mixing them would raise. Its high branch logs a `warning` carrying the row id and the
    computed value, so the number survives where an operator can find it (NULL alone collides three
    meanings: swept, unrepresentable, bulk-terminated).
  - `finalize_orphaned_skipped_executions` keeps its literal `duration_ms=0` (a skipped row ran for
    zero time — that *is* a measurement).
  - Invariant #16 applies: `src/scheduler` cannot import `utils/helpers.py`, so the helper is a
    **vendored behavioural mirror** in `src/scheduler/utils.py`, parity-tested — not an import.
- **NULL is already a blessed value on terminal rows**: canary **E-03**
  (`canary/invariants/e03_completed_rows_populated.py`) deliberately omits a `duration_ms IS NOT
  NULL` clause because the bulk queue-terminators already leave it NULL. The column is already
  nullable — **no schema change, so Invariant #9's dual-track migration is not engaged** (no SQLite
  `MIGRATIONS` entry, no Alembic revision, no `schema.py` / `tables.py` edit).
- **The column is deliberately NOT widened.** `execution_timeout_seconds` is hard-bounded to
  [60, 7200] (TIMEOUT-001), so a legitimate `schedule_executions` duration tops out at 7.2M ms —
  298× below the int4 ceiling — and `agent_loop_runs.duration_ms` is copied from an execution, so it
  inherits that bound. Stated honestly, that bound does **not** cover `agent_activities` (non-dispatch
  activity types have no owning closer and can be arbitrarily old — the §10.15 class) or
  `voip_call_logs` (`VOIP_MAX_CALL_DURATION` is an unvalidated env int). So the helper is required
  **regardless of column width**, and widening is an independent, optional hardening — deferred, not
  an alternative. Widening would also not fix the poison-transaction property above. Four OSS
  tables carry the column (`schedule_executions`, `agent_loop_runs`, `agent_activities`,
  `voip_call_logs`), not the six the issue names.
- **Hostile input path closed in the same change**: `models.TaskResultPayload.execution_time_ms` is
  agent-supplied and was unbounded, arriving on the #1083 async result callback and landing in two
  `Integer` columns — bounded to `ge=0, le=2**31-1`.
- **Reader contract**: every consumer already tolerates NULL — two NULL-skipping SQL `AVG`
  aggregates, four guarded `int()` call sites, **zero** `ORDER BY` / comparison / `sorted()` on the
  column, and every Pydantic duration field `Optional`. One user-visible change:
  `ReplayTimeline.vue` renders a swept activity as a 30 s bar flagged *estimated* instead of a
  fabricated ~120-minute one.
- **Operator remedy for an already-wedged instance**: the upgrade **restart** self-heals — boot
  recovery closes the rows, capacity is released, `_reconcile_orphaned_slots` reclaims the slot, and
  canary **E-01** (pinned permanently critical by this bug, with no way to clear it) goes green on
  the next cycle. No manual SQL required post-upgrade.
- **Guards**: `tests/unit/test_2434_duration_overflow.py` (the regression proof — **db-ops layer,
  never the service layer**, which catches and returns falsy so a service-layer test passes on
  pre-fix code; seeds **two** stale rows so the batch-integrity property is what is pinned, since a
  one-row seed passes against a per-row `except`), the extended AST source guard in
  `tests/unit/test_1832_duration_clamp.py` (now covering `ast.keyword` sinks — `.values(duration_ms=…)`
  is the actual sink at all six fabrication sites — and classifying acceptance per site), and
  `tests/unit/test_1713_scheduler_utils_parity.py` for the vendored mirror. The proof requires
  **PostgreSQL**: a SQLite-only run cannot fail, so `schema-parity.yml` (a *required*, unconditional
  check that already path-matches `src/backend/db/**` and `utils/helpers.py`) now stands up a
  `postgres:16-alpine` service and exports `TEST_POSTGRES_URL` for the backend-parametrized tests.
- **Flow**: `docs/memory/feature-flows/cleanup-service.md`,
  `docs/memory/feature-flows/activity-stream.md`,
  `docs/memory/feature-flows/dashboard-timeline-view.md`

### 10.16 Template-Declared Schedules at Creation (trinity-enterprise#89)
- **Status**: ✅ Implemented (2026-08-02, trinity-enterprise#89, sub of Epic #122)
- **GitHub Issue**: trinity-enterprise#89 (code lands as a public `abilityai/trinity` PR)
- **Description**: An agent template's `template.yaml` may declare a `schedules:` block. The
  abilities plugin ecosystem (`create-agent` wizards, `agent-dev:add-pipeline`, `trinity:onboard`)
  treats that block as the **design source of truth** for an agent's recurring tasks, but Trinity
  never read it — only `/trinity:sync` reconciled it onto a live instance. An agent created from the
  same template through the UI, the API, or MCP got **none** of its declared schedules. Creation now
  materializes them through the existing `db.create_schedule` path, for **both** `github:` and
  `local:` templates.

#### The declared block
```yaml
schedules:
  - name: daily-briefing          # required, non-empty string, ≤ 200 chars, unique in the block
    cron: "0 9 * * *"             # required, non-empty string, strict 5-field Unix cron
    message: /daily-briefing       # required, non-empty string, ≤ 10 000 chars (truncated beyond)
    enabled: true                  # optional bool; anything else → False + a named error
    timezone: Europe/London        # optional string, IANA zone (see below); default "UTC"
    description: ...               # optional string, ≤ 1000 chars (`purpose:` is an accepted alias)
    id: sched-1                    # IGNORED — Trinity mints its own schedule id
```
- Required-key shape mirrors `system_service.validate_manifest` (`name`/`cron`/`message`).
- **Unknown keys are ignored** (AC #1) — a plugin may carry extra design metadata.
- `timeout_seconds`, `model`, and `allowed_tools` are deliberately **not surfaced**.
  `ScheduleCreate.timeout_seconds` defaults to `None` = "inherit the agent's
  `execution_timeout_seconds`" (#913), so every materialized schedule sits inside the §35 agent-cap
  ceiling **by construction** and can never trip `schedule_timeout_exceeds_agent_cap`.

#### Reader — `services/template_schedules.py` (new leaf)
- Public surface: `schedule_shape_errors(block) -> List[str]` and
  `normalize_declared_schedules(block) -> List[dict]`, both over one private `_parse()` so the
  error list and the accepted list can never disagree. Mirrors the sibling
  `credential_shape_errors` / `credential_mcp_server_names` convention (trinity-enterprise#128).
- **Total function contract — `template.yaml` is untrusted input and the reader never raises.**
  `yaml.safe_load(...) or {}` can yield a scalar, a list, or a mapping at any level:

  | Input | Behaviour |
  |---|---|
  | absent / `None` | `[]`, no error (a commented-out block is not a problem) |
  | `schedules: "yes"` / `5` / `true` / `{a: b}` | `[]` + named error |
  | `[null]`, non-mapping entry | entry dropped + named error |
  | missing / non-string / empty `name`, `cron`, `message` | entry dropped + named error |
  | non-string `timezone` | entry dropped + named error |
  | invalid cron (`@daily`, 6-field, `99 99 * * *`) or unknown timezone | entry dropped + named error |
  | timezone pytz knows but the runtime's IANA database cannot resolve (#1823) | entry dropped + named error naming the missing tz data — **never** a 500 |
  | `name` > 200 / `description` > 1000 | entry dropped + named error |
  | `message` > 10 000 | truncated + named error |
  | duplicate `name` within the block | second and later dropped + named error |
  | non-bool `enabled` | entry kept with `enabled=False` + named error (fail-safe) |
  | more than `MAX_DECLARED_SCHEDULES` (20) entries | truncated to 20 + named error |
- **Error-string discipline**: an error carries the **entry index, the key, and a YAML type name**
  — never the `name` or `message` *value*. Those strings are author-controlled, unbounded, and
  prompt-injection-shaped, and the error list is persisted into the compatibility report
  (`agent_compatibility_results.checks_json`), rendered in the UI, and echoed into the catalog
  response. The **cron** string is the one echoed value — bounded and printable-filtered by a local
  4-line helper (the leaf cannot import `template_service._sanitize_for_warning` without closing an
  import cycle; the two are comment-linked).
- **Strict cron at the reader** (`services/schedule_validation.validate_cron_expression`, the same
  validator the dedicated scheduler registers with, #1472). This is a **materialization** gate, not
  a report verdict: `_calculate_next_run_at` *swallows* a bad cron and returns `None`
  (`db/schedules/crud.py`), and `set_schedule_enabled` never re-validates — so an unvalidated entry
  would create a **zombie schedule**: a row that exists, shows no next run, and never fires.
- **A valid `timezone` is one BOTH resolvers accept (#1823)** — not "a pytz zone", which is what this
  doc said and what #1472 implemented. The scheduler's chain is
  `pytz.timezone(name)` → `CronTrigger(timezone=…)` → APScheduler `astimezone()` →
  `zoneinfo.ZoneInfo(name)`. pytz bundles its own complete database and accepts every IANA
  *backward-compatibility alias* (`Europe/Kiev`) everywhere; `zoneinfo` reads the system database
  plus the optional `tzdata` wheel, so it is the strictly narrower — and actually binding —
  constraint. `validate_timezone` probes both, and `validate_cron_expression` **delegates** to it, so
  the create route (which calls only the latter) and the update route (which calls the former)
  cannot enforce different contracts. Aliases are **supported, not normalized**: the shipped images
  install `tzdata-legacy` + the `tzdata` wheel, guarded by
  `tests/unit/test_1823_tz_capability_parity.py`. An unresolvable zone is a named 400 at the API and
  a **permanent** (bounded, non-retrying) `_add_job` failure in the scheduler — never a 500, and
  never the 60s retry storm that froze `next_run_at`.
- **A fire time never goes backwards across a DST transition (#3940)**: APScheduler 3.11.0's
  `CronTrigger` answered a fire time EARLIER than the previous one at every fall-back for a
  minute-stepped cron with `hour='*'` in a zone leaving summer time (`*/30` in Europe/Lisbon:
  01:00Z, 00:30Z, 01:00Z, ...), with pytz and `zoneinfo` zones alike. The job loop never advanced,
  the scheduler grew without bound, and two hosts ran out of memory on 2026-10-25. The images pin
  **APScheduler 3.11.3** (fixed since 3.11.1), and every user schedule registers
  `src/scheduler/cron_trigger.py::MonotonicCronTrigger`. An answer not after the previous fire time
  (earlier, or EQUAL — the `0 1 * * *` shape) is retried once, asking for the first fire time
  after `previous + 1s` in UTC, which lands on the correct schedule; only if the retry is not after
  the previous fire time either does it fall back to `previous + 1 minute`. Logged once per trigger. It compares and adds on UTC
  instants only: two datetimes sharing a zone compare by wall clock, and local arithmetic resets
  `fold`, so either mistake lets a backwards time through inside the repeated hour. Guarded by
  `tests/unit/test_3940_cron_dst_fold.py`, which also requires `tests/requirements-test.txt` to pin
  the image's exact APScheduler, so CI cannot pass on a fixed release while the images ship a
  broken one.
- `MAX_DECLARED_SCHEDULES = 20` lives in the reader, so the catalog surface and the materializer
  inherit the same cap. (Verified: the platform has no other per-agent schedule cap.)

#### Catalog surface (AC #1)
- Both builders surface `schedules` (the **normalized** list, not the raw block) and
  `schedule_errors`: `template_service._build_template` (GitHub) and `_build_local_template`
  (local). Parity is explicit — the pre-existing asymmetry (`persistent_state` is surfaced only by
  the GitHub builder) means it cannot be assumed.
- `_template_schedules()` logs exactly one WARNING per malformed template naming the id; the
  template still lists. A broken `schedules:` block costs that template its schedule metadata, not
  its place in the catalog (the trinity-enterprise#128 / #1835 contract).
- **Both GitHub catalog list paths are now fenced** per-template (`get_all_templates`), matching the
  local path's fence. They were bare list comprehensions, so any raise inside `_build_template`
  would 500 the whole GitHub half of `GET /api/templates`.

#### Materialization at creation (AC #2)
- `_TemplateResolution.declared_schedules` is the **normalized carrier populated by both resolver
  branches**. It is deliberately *not* `template_data`: that field is raw template YAML on the
  `local:` path and `{}` on the `github:` path, and `_stage_config_files` gates credential-file
  generation on `if template_data:` — merging the two shapes would change credential generation for
  every GitHub agent.
- The `github:` branch fetches the raw `template.yaml` via
  `template_service.fetch_template_metadata_for_create(repo, pat=…, ref=…)` — the
  **creation-resolved PAT** (per-agent → per-user → global, ent#162) and the **parsed `@branch`
  ref**, bypassing the 10-minute catalog cache. The catalog's own metadata fetch uses the *global*
  platform PAT with no `?ref=`, so a user creating from their own private repo with their own
  per-user token would silently get zero schedules, and `github:owner/repo@feature` would
  materialize `main`'s. The fetch is **non-fatal and never silently empty**: any failure logs a
  WARNING naming the repo, the status, and the likely cause.
- `crud.reconcile_declared_schedules(agent_name, declared, owner_username)` runs inside
  `_materialize_agent_files`, beside the `persistent_state` (#383) and `data_paths` (#1169) steps.
  **Every step in that function is non-fatal by design — creation must never fail because a
  schedule didn't materialize.** The helper is shaped as a *reconcile* primitive (takes
  `agent_name`, not `AgentConfig`) so a future operator-triggered "re-apply template" can reuse it.
- Ghost agents are skipped at the caller (`config.ephemeral`) — schedules on an ephemeral agent are
  a 400 by ent#69 fleet hygiene, and a new caller must exclude ghosts itself.
- `db.create_schedule` **returns `None`** (it does not raise) on three paths — unknown user, no
  agent access, and the #1445 `is_agent_live` no-orphan gate. The materializer checks the return
  value and counts a falsy result as *failed*, mirroring `system_service`. The summary INFO line
  reports created / skipped-existing / skipped-invalid / failed derived from **actual outcomes**,
  never from the input length.
- Ordering is already correct: `_register_agent` runs before `_materialize_agent_files`, so
  `is_agent_live()` is satisfied.

#### `enabled:` semantics (AC #3)
- A declared `enabled: true` **is honored**; an unspecified `enabled` defaults to **`False`**.
  Passed explicitly to `ScheduleCreate`, whose own default is `True`.
- Safety rests on the platform master gate, not on the flag: `agent_ownership.autonomy_enabled` is
  `INTEGER DEFAULT 0` and `register_agent_owner()` has no parameter for it, so a newly created agent
  can never have autonomy on; a cron fire against an autonomy-off agent is skipped with no execution
  row. Honoring also gives the UI a real "Next run" — `db.create_schedule` computes `next_run_at`
  only when `enabled` is true.
- **Documented caveat (pre-existing, and the actual control):** `set_autonomy_status` force-enables
  **every** schedule on the agent when an owner turns autonomy on, with no filter — so per-schedule
  `enabled` intent is erased at the first toggle whether the row was written `0` or `1`. Forcing
  `False` at creation would therefore prevent nothing. Making `set_autonomy_status` stop clobbering
  per-schedule intent is the real guard and is tracked as **#1945** (P2, `type-bug`).

#### Idempotency (AC #4) — three places, all required
1. **At creation** — name-match read-then-skip against `db.list_agent_schedules(agent_name)` before
   each insert. No recreate hook is added: container recreate goes through `lifecycle.py`, and an
   eager re-materialize would **resurrect schedules an operator deliberately deleted**.
2. **Within the declared block** — `normalize_declared_schedules` dedupes by name (first wins,
   named error), and the materializer adds each created name to the seen-set as it goes.
3. **Manifest deploy** — `system_service.create_schedules` runs *after* `create_agent_internal`, so
   post-#89 it is the second schedule producer for the same agent. It gains the same name-match
   skip; otherwise a manifest declaring `daily-briefing` on a template that also declares it yields
   two rows.
   **Apply mode (trinity-enterprise#695, roadmap §16.5.4) is the one deliberate exception on this
   path.** For a member apply creates it re-reads the member's schedules after creation, and a
   same-named template row is **updated** to the manifest's declared fields (`cron`, `message`, and
   `timezone` / `description` only when declared) instead of skipped; on an existing member the same
   rule applies to every live row the manifest names. It never writes `enabled` on a matched row
   (a difference is reported, `enabled_differs`) and never deletes a row (live rows the manifest does
   not name are reported, `schedule_undeclared`). Matching is by exact name because no identity
   column exists — a deliberate departure from trinity#1198's "never adopt an unlinked row": with no
   identity every row is unlinked, so following it literally would make an in-place update
   impossible. It fails closed: two live rows with one name refuse the run
   (`schedule_name_ambiguous`), and a manifest naming one schedule twice is `schedule_declared_twice`.
- There is **no** `UNIQUE(agent_name, name)` index on `agent_schedules` and none is added: it is a
  schema change (Invariant #3, dual-track) and would fail on installs already holding
  duplicate-named schedules. Known blind spot: `list_agent_schedules` excludes soft-deleted rows, so
  a soft-deleted schedule of the same name does not suppress a re-create.

#### Compatibility validation (AC #5)
- **T-018** (`soft`, `static`, category `T`, not `claude_only`): *"schedules block entries are
  well-formed"* — **structural** validity only (presence/type of `name`/`cron`/`message`, entry
  shape, block shape, cap), via `template_schedules.schedule_shape_errors`. It deliberately does
  **not** report cron syntax: **A-002** already ships as *"cron expressions are valid"*, and two
  contradicting cron authorities in the same report on the same field is worse than either alone.
- **A-002 is corrected in the same change.** Its private `_valid_cron` was a per-field
  `^[\d*/,\-]+$` regex — it **rejected** `0 9 * * MON` (valid) and **accepted** `99 99 * * *`
  (invalid). It now delegates to `validate_cron_expression`, so the report agrees with both the
  scheduler and the materializer. *Validate a config with the same parser the executor uses.*
- **T-018 fails closed.** `run_static` converts a raising check into `skipped`, and `_counts` counts
  only `status == "fail"`, so a raising *soft* check drops `soft_count` 1→0 and flips
  `overall_status` from `issues` to `compatible` — a validator that breaks reports "healthy", and
  `_report_from_persisted` replays that clean bill of health from `checks_json` on every
  stopped-agent read. T-018 therefore catches its own `Exception` and returns `_fail`, carrying
  `type(e).__name__` **only** (never `str(e)`, which would embed untrusted template content into a
  persisted, UI-rendered blob).
- Two in-radius corrections ship with it: **`c_p006`** (a **HARD** check) iterated
  `data.get("schedules") or []` with no `isinstance(..., list)` guard, unlike all four of its
  siblings — `schedules: 5` raised `TypeError` and made a HARD check silently vanish from
  `hard_count`; and **`run_static` now logs** the swallow (it previously recorded `check_error` with
  no log line anywhere, for all ~100 checks).

#### Blast radius and non-goals
- **Zero on the default install.** Of the bundled templates only `demo-analyst` and
  `demo-researcher` declare `schedules:` and both are `hidden: true`; `local:scout/sage/scribe` (the
  ent#124 default manifest fleet) declare none. Zero declared schedules ⇒ zero behaviour change.
  No migration, no feature flag, no new endpoint, no new Pydantic model.
- **Invariant removed, named deliberately:** `config/manifests/default-system.yaml` records as an
  ent#124 decision *"No `schedules:` — a zero-credential fresh install must not accumulate failing
  cron executions."* #89 transfers that control from the manifest author to the template author with
  no opt-out (a manifest can only add schedules, never suppress a template's; apply mode, roadmap
  §16.5.4, may change a template row's declared fields, but never arms, disarms or deletes one).
- **Amplification to note, not gate:** a schedule `message` carries the same trust level as that
  template's `CLAUDE.md` and skills — no new trust boundary. But an agent-scoped MCP key holding
  `create_agent` can now spawn an agent from an arbitrary `github:` template *and* mint recurring
  autonomous tasks on it. Bounded by `autonomy_enabled=0`, `MAX_DECLARED_SCHEDULES`, the ghost skip,
  and ent#69's ephemeral-caller refusal.
- **Out of scope**: no `deploy_system` fallback to a template's declared block when the manifest
  omits one; no recreate/repull hook; no `timeout_seconds`/`model`/`allowed_tools` surface.
- **Flow**: `docs/memory/feature-flows/template-processing.md`,
  `docs/memory/feature-flows/scheduling.md`,
  `docs/memory/feature-flows/agent-compatibility-validation.md`

### 10.17 Client-Side Cron Validation (#925)
- **Status**: ✅ Implemented (2026-08-13)
- **GitHub Issue**: #925
- **Description**: The schedule form validated cron expressions only at save time — the backend's
  400 was the first feedback — and a stored-invalid row (legacy croniter-era data, or rows created
  before a validator tightening) sat in the list indistinguishable from a healthy one. The frontend
  now pre-validates as the user types (design-system p17) and marks invalid stored rows.
- **Requirement — mirror contract, not a second grammar**: the client validator
  (`src/frontend/src/utils/cronValidation.js`, pure leaf, **zero npm deps**) is a hand-rolled
  mirror of the backend's exact acceptance grammar —
  `services/schedule_validation.py::validate_cron_expression` = strict 5-field split +
  `_dow_to_apscheduler` translation (ported verbatim, branch order included) + APScheduler 3.11
  field rules (`AllExpression`/`RangeExpression`/name-range prefix expressions, step-span rule,
  Python-truthiness `last or MAX` fallback — deliberately `||` not `??` in JS). Cron libs
  (`cron-parser`, `cronstrue`) were rejected: they implement a foreign grammar with ≥8 proven
  verdict disagreements (`@daily`, 6-field, dow `0-6`, `last`, `7/2`, `L`/`#`, step-span,
  `5/2`). This is the learnings.md #1472 lesson ("validate with the parser that registers")
  applied one level up: the client validates with a pinned mirror of that parser.
- **Drift alarm — shared fixture asserted by both suites**: the grammar contract is
  `tests/fixtures/cron-grammar-cases.json` (~110 rows, **generated from a probe against the live
  backend validator, never hand-typed**). `tests/unit/test_925_cron_grammar_fixture.py` re-proves
  every row against `validate_cron_expression` in the backend CI env (an APScheduler bump that
  changes the grammar fails there loudly); `src/frontend/tests/unit/cronValidation.spec.js`
  asserts the client mirror agrees row-for-row. Quirk rows (prefix-matched names `MON/999` /
  `jan/0` / `lastx`, comma-translation asymmetry `0-6,1` vs `0-6`, falsy-zero `0-0/2`) are
  pinned and must NOT be "fixed" — parity outranks tidiness.
- **Fail-open posture**: the validator is total (`String(expr ?? '')`) and a top-level catch
  returns `{valid: true}` + `console.error` — an internal port bug must not brick the panel or
  block saves. The backend 400 remains the enforcement authority; client validation is UX only.
- **Form gating**: inline error in a reserved-footprint slot (the format-hint line doubles as the
  error slot — no modal jump, p4/p6); submit disabled **only when non-empty AND invalid** — an
  empty cron keeps the native `required` bubble path; while **editing**, an invalid (incl.
  empty/whitespace) stored cron shows its error unconditionally so the disabled Update button is
  never unexplained; while creating, errors appear only after first blur (no mid-typing flash).
- **List surface**: each stored row with an invalid `cron_expression` renders a warning triangle
  inside its cron chip, tooltip + aria-label exactly `Invalid cron expression` (shape + hue,
  p24). Presets are sourced from the exported `CRON_PRESETS` so "presets never warn" is tested
  against the shipped list.
- **Documented divergence (client-stricter only)**: the client accepts ASCII digits only where
  Python's `int()`/`\d` also accept Unicode digits / `+` signs / underscores — rejecting e.g.
  `٥ * * * *` that the server accepts. Direction is client-stricter on absurd input; the
  damaging direction (client-invalid/server-valid false warnings on real input) is guarded by
  the quirk rows. The fixture marks such rows `divergence: "client-stricter"`.
- **Out of scope**: no backend runtime change (400 contract byte-preserved); no server-side
  migration/repair of stored invalid rows; no client timezone validation (the form select is a
  fixed known-good list; cron field validity is timezone-independent).
- **Flow**: `docs/memory/feature-flows/scheduling.md` (§ Client-side cron validation)

### 10.18 A schedule can run a script playbook (#1512)
- **Status**: ✅ Implemented (#1512). A schedule whose message is `/name [args]` for a playbook that declares `script:` runs that script with no model (requirements `skills.md` §21.8). A schedule gains no new field. Such a run is never retried by `max_retries` (the next tick is the retry), its row carries `script_run`, and it is capped at 120 s or the agent's execution timeout, whichever is lower.

---

## 34. Agent-Defined Pipelines (#919)

### 34.1 Standardized Pipeline Introspection Surface (#919)
- **Status**: ✅ Implemented (2026-06-26)
- **Implements**: Issue #919
- **Description**: Trinity-compatible agents that run long-running
  multi-stage pipelines (perception → incubation → synthesis → publish →
  measure, or similar shapes) expose their pipeline state to Trinity
  through two standardized read-only file paths inside the agent
  container. Trinity stays a fleet orchestrator — it does **not** own
  the DAG, the execution semantics, or the recovery policy. The agent
  owns all of that via existing primitives (schedules CRUD, events,
  operator queue, pre-check hook, `dashboard.yaml`). Trinity's only
  contribution is making the agent's pipeline state uniformly
  discoverable. This binds the open-source core and agent-owned
  pipelines: the core runs no central engine. An edition module may add
  declared, platform-run workflows through the documented provider slots
  (CLAUDE.md rule 8); it never reads or drives an agent-owned pipeline.
- **File convention** (the canonical contract):
  - `~/.trinity/pipelines/<pipeline_id>.yaml` — pipeline definition
    (DAG, stages, transitions, preconditions, retry/escalation policy)
  - `~/.trinity/pipeline-state/<pipeline_id>/<instance_id>.json` —
    runtime state (current stage, attempt count, health, blockers,
    open escalations, per-stage metrics)
- **MCP tools** (thin file-reads via the existing `agent_files`
  router — no new backend endpoints, no new DB tables, no parsing of
  pipeline semantics in backend code):
  - `list_agent_pipelines(agent_name)` — enumerates pipelines from
    `~/.trinity/pipelines/*.yaml` with health summaries
  - `get_agent_pipeline_state(agent_name, pipeline_id, instance_id?)`
    — returns parsed state JSON; 404 (not 500) on missing pipeline
    or instance
- **Schemas**: `docs/schemas/agent-pipeline.schema.json` and
  `docs/schemas/agent-pipeline-state.schema.json` define both files
  authoritatively and are shipped alongside the
  Trinity-Compatible Agent Guide.
- **Operator-queue convention**: when an agent files an escalation
  related to a pipeline, the queue item's `context` JSON includes
  `{ pipeline_id, instance_id, stage }` so escalations group by
  pipeline in the UI. No backend schema change — `operator_queue.context`
  already accepts free-form JSON.
- **Heartbeat skill (agent-side, not Trinity)**: the agent runs a
  single `pipeline-tick` skill on a cron schedule that owns stage
  advancement, retry, and escalation. The pre-check hook gates the
  heartbeat so it's near-free when no pipeline needs attention. The
  heartbeat is shipped by the `agent-dev:add-pipeline` plugin in
  `abilityai/abilities`, not by Trinity.
- **Out of scope**: DAG execution engine in backend; cross-agent DAGs
  (expressed as event chains between independent per-agent pipelines);
  GUI editor for `pipeline.yaml`; persisting pipeline state in
  Trinity's database.
- **Implementation** (2026-06-26): shipped as an **MCP-only** change —
  `src/mcp-server/src/tools/pipelines.ts` adds the two tools over the
  **existing** `GET /api/agents/{name}/files` (recursive list) and
  `/files/download` (read) surfaces via two new thin client methods
  (`listAgentFiles`/`downloadAgentFile`, sharing a `_fetch` helper). No
  backend router/service, no agent-server endpoint, no DB table (Invariant
  #8/#13 satisfied by reuse). Hardening: `pipeline_id`/`instance_id` are
  zod-validated `^[A-Za-z0-9._-]+$` and reject `..`/`/`/encoded-slashes
  **before** any download (the download endpoint has no deny-list — a P1
  traversal guard); definition YAML is parsed with a 256 KiB pre-parse size
  cap + duplicate-key rejection + alias-expansion guard, and a malformed
  single file is an item-level error that never aborts the list. Latest
  instance is selected by state-file mtime (tie-break: lexical
  `instance_id`), keeping the read fan-out at one download per pipeline
  (capped at 50 pipelines, truncation logged). Error contract: only a 404
  maps to empty/not-found; a 400 (agent stopped) or 5xx (unreachable)
  surfaces as a distinct real error. Authoritative file schemas live in
  `docs/schemas/agent-pipeline.schema.json` and
  `agent-pipeline-state.schema.json`; the agent guide documents the
  contract, the operator-queue `context` convention, and the adoption note.
## 35. Schedule Timeout Validation (#929)

### 35.1 Agent Cap as Schedule Ceiling (#929)
- **Status**: ✅ Implemented (#930)
- **Implements**: Issue #929
- **Description**: `agent_ownership.execution_timeout_seconds` becomes
  a hard ceiling for `agent_schedules.timeout_seconds`. The two
  settings previously coexisted as independent knobs with no
  enforcement between them — schedules silently won, and the agent
  cap applied only to the chat/ad-hoc fallback path. That divergence
  trapped operators who assumed `min(agent, schedule)` semantics from
  the side-by-side UI. Approach A from #929: validate at write time
  so the operator's mental model snaps into place — the agent cap is
  a real ceiling, exceeded values fail fast at config time instead
  of silently surviving until SIGKILL.
- **Validation rules**:
  - `POST /api/agents/{name}/schedules` — 400 if
    `body.timeout_seconds > agent.execution_timeout_seconds`.
  - `PUT /api/agents/{name}/schedules/{id}` — 400 if the new
    `timeout_seconds` would exceed the agent cap.
  - `PUT /api/agents/{name}/timeout` — 400 if the new agent cap
    would drop below any non-deleted schedule's `timeout_seconds`
    (caller must raise the cap before lowering individual schedules,
    or vice versa).
- **Error contract**: 400 responses use FastAPI `HTTPException` with
  a structured detail dict so clients can branch on the cause:
  ```json
  {
    "error": "schedule_timeout_exceeds_agent_cap",
    "message": "Schedule timeout 7200s exceeds agent execution_timeout_seconds 3600s. Raise the agent cap via PUT /api/agents/{name}/timeout first.",
    "agent_cap_seconds": 3600,
    "requested_seconds": 7200
  }
  ```
  and respectively `agent_timeout_below_active_schedules` for the
  agent-cap-lowering path (carries
  `max_schedule_timeout_seconds` + the offending schedule list).
- **DB accessor**:
  `db.find_active_schedules_exceeding_timeout(agent_name, ceiling)` —
  returns `[{id, name, timeout_seconds}, …]` for every non-soft-deleted
  schedule whose `timeout_seconds > ceiling`, ordered DESC. Powers the
  agent-timeout endpoint's 400 detail payload (operator sees which
  schedules block the cap-lowering). Schedule endpoints compare
  directly against `db.get_execution_timeout(agent_name)`.
- **No retro-validation**: pre-existing rows that violate the
  invariant (`schedule.timeout_seconds > agent.execution_timeout_seconds`)
  are left alone — the migration story is "next edit fixes it." The
  agent-cap-lowering check still sees those rows so the operator can't
  make the gap *worse*.
- **Orthogonal SIGKILL error-message fix** (same PR): the agent-side
  signal-exit classifier in
  `docker/base-image/agent_server/services/error_classifier.py`
  emitted `"Likely cause: schedule/agent timeout exceeded, OOM kill,
  or operator cancel."`. With the cap enforced at write time, the
  "/agent" disjunction is dead — schedules can never run past the
  cap. Message simplified to surface the schedule timeout
  unambiguously.
- **Out of scope**: exposing `timeout_seconds_effective` /
  `capped_by` on the schedule response (Approach B from #929 —
  would be trivially identical to `timeout_seconds` under A and
  pure clutter); retrofitting the SIGKILL message to know whether
  OOM vs timeout fired (agent has no signal for that distinction).

---

## 37. MCP Dispatch Timeout Recovery (#914, #2661)

### 37.1 `chat_with_agent` Gateway-Timeout Receipt (#914)
- **Status**: ✅ Implemented (#933)
- **Implements**: Issue #914
- **Description**: `mcp__trinity__chat_with_agent` in default sync
  mode (`parallel=false`) holds the MCP-gateway → backend → agent HTTP
  chain open for the entire agent execution. When the agent takes
  longer than the MCP client's request timeout (~30-60s observed),
  the tool call returns the generic `fetch failed` — but the request
  was successfully queued on Trinity and the agent IS running it.
  A reworded retry then queues a second execution of the same work,
  burning compute and agent time. (Earlier text here blamed a
  "concurrent-duplicate guard" that kills the duplicate mid-execution;
  no such guard exists — see §37.5.) This change is the
  MCP-client-surface fix for #408 / #428's long-running dispatch family.
- **Approach**: an MCP-server-side timeout (~25s, under the typical
  gateway ceiling) aborts the backend `fetch` early. The MCP server
  then queries `GET /api/agents/{name}/executions` for a recent
  matching execution row (`triggered_by in {mcp, agent}`,
  `source_mcp_key_id == this key`, non-terminal status, started
  within the last ~30s) and returns a **structured receipt** to the
  caller instead of letting `fetch failed` propagate:
  ```json
  {
    "status": "queued_timeout",
    "agent": "bdr-agent",
    "execution_id": "fZv-iXtUXSolY1wzPO7T6w",
    "message": "MCP-server timeout (25000ms) on chat_with_agent — the task is still running on 'bdr-agent'. Do not re-send: read the outcome with get_execution_result(agent_name=\"bdr-agent\", execution_id=\"fZv-iXtUXSolY1wzPO7T6w\"). A timeout is not a failure (#914)."
  }
  ```
- **No-match fallback**: when the lookup turns up nothing (no rows
  on the agent, or the executions endpoint itself is unreachable),
  the abort error is rethrown with a clearer hint so the caller
  knows to check the dashboard before retrying. The receipt is a
  best-effort heuristic, not an atomic protocol guarantee.
- **MCP `chat_with_agent` tool description** is updated to
  document the new `queued_timeout` return shape so the caller's
  agent / LLM can branch on it correctly.
- **Configurability**: `MCP_CHAT_TIMEOUT_MS` env var on the MCP
  server (default 25000) lets operators dial the abort window for
  unusually slow networks. The 25s default sits comfortably below
  the 30-60s gateway ceiling observed in the issue.
- **Out of scope**:
  - Real push-completion redesign (#408 / #428) — this is the
    cheap interim until that lands.
  - Idempotency keys (#914 comment) — needs new backend column
    + write-path coordination; bigger surface. **Superseded by
    #2661**: the column shipped with RELIABILITY-006 (#525), and
    37.2 now reads the `execution_id` the backend already returns
    on an in-flight 409.
  - Backend-side change to return `execution_id` as a streaming
    response header on long calls — would obsolete the heuristic
    lookup but requires a `chat_with_agent` API contract change.
    Still out of scope, and for a firmer reason than "contract
    change": the handler is non-streaming, so headers cannot
    precede the body — `task_execution_id` is only assembled once
    the agent has answered.

### 37.2 Sync `/task` Gateway-Timeout Receipt (#2661)
- **Status**: ✅ Implemented (#2661)
- **Implements**: Issue #2661
- **Description**: 37.1 covered the synchronous `/chat` route only.
  `chat_with_agent(parallel=true, async=false)` dispatches through
  `client.ts::task()`, which held the backend fetch for
  `timeout_seconds + 60` (up to 7260s). The MCP client's own gateway
  timeout kills the JSON-RPC call long before that, so the caller saw
  a bare `fetch failed` while the target kept running — no receipt,
  no `execution_id`. The tool description's advice ("poll
  `get_execution_result` instead of retrying") was unreachable on this
  route because the caller never received an id. Fleet incident
  2026-09-08: every duplicate dispatch in a three-hop cascade was a
  re-send after "could not confirm delivery" on this path.
- **Why 37.1's matcher could not simply be reused**: `/chat` is
  queue-serialised, so "newest non-terminal MCP row wins" is
  near-unambiguous there. `/task` exists to run N tasks concurrently
  (`max_parallel_tasks`, default 3), and **every** filter that matcher
  applies — `triggered_by`, `source_mcp_key_id`, the recency window —
  is identical across one caller's concurrent tasks. Mirroring it would
  have handed caller A the `execution_id` of caller B's task; A then
  polls and acts on a well-formed **foreign** result. Silent wrong data
  is worse than the loud `fetch failed` it replaces, so the receipt is
  emitted only when attribution is *provable*.
- **Attribution rule (applies to every route — state it once)**:
  1. **Exact, when the backend already knows.** A duplicate dispatch
     under the same `Idempotency-Key` answers `409` carrying
     `execution_id` (RELIABILITY-006). That is an exact key→execution
     mapping and is read directly rather than discarded as an opaque
     `API error (409)`.
  2. **Otherwise identify, never guess.** The executions scan matches
     on the call's own `message` in addition to the key id and trigger
     set, and **returns nothing when more than one candidate survives**.
     Ambiguity yields no receipt — which is exactly the pre-#2661
     behaviour, so refusing to guess is never worse than before.
  3. The trigger set is **per call site**, not a widened shared
     constant: `/chat` keeps `{mcp, agent}`; `/task` additionally
     accepts `self_task` (SELF-EXEC-001). Widening the shared list
     would let a `/chat` abort attribute a concurrently-running
     parallel self-task row — a regression in the already-shipped route.
- **Recovery must be bounded**: the abort exists because the gateway
  ceiling is near; the lookup that follows spends what is left of that
  budget. It gets its own short deadline (`MCP_RECOVERY_TIMEOUT_MS`,
  default 5000) and does **not** re-authenticate on 401, so a slow
  backend — the usual cause of the abort — cannot make the recovery
  reproduce the very `fetch failed` it exists to prevent.
- **`AbortError` only**: a `TypeError` (transport failure) may mean the
  request never reached the backend. On the concurrent `/task` route a
  peer execution is the normal state, so recovering from a transport
  error would attribute someone else's row. `/chat` keeps its historical
  `TypeError` branch.
- **Configurability**: the recency window is **derived** from
  `MCP_CHAT_TIMEOUT_MS` (`timeout + 10s`), not a fixed 30s. The fixed
  window was a latent defect in 37.1: raising the documented knob to
  ≥30s put every candidate row outside the window, silently degrading
  every receipt on both routes to the no-match throw.
- **`timeout_seconds` in sync parallel mode**: now bounds only the
  agent-side run, not the client wait. A value above
  `MCP_CHAT_TIMEOUT_MS` yields a receipt at the ceiling rather than a
  held connection. (The parameter was already deprecated by #1068.)
- **Out of scope**:
  - `fan_out` (the third route of this class) — closed by #2670, §37.3.
  - A read-only `(scope, key) → execution_id` probe endpoint, which
    would retire the heuristic on every route at once. Tracked
    separately; deliberately not built under a P1 incident fix because
    it is new authenticated surface.
  - Re-POSTing the dispatch with the same key as a "probe":
    `idempotency_service.begin()` fails **open**, so on that path the
    probe would dispatch a second execution — precisely the bug being
    fixed.
### 37.3 `fan_out` Gateway-Timeout Receipt + Batch Read Surface (#2670)
- **Status**: ✅ Implemented (#2670)
- **Implements**: Issue #2670
- **Description**: the third and last route of the #914 class, and the
  one that hits it most reliably — a fan-out dispatches N tasks and by
  construction runs longer than any single one of them, so it exceeds
  the gateway ceiling more often than the two routes already fixed.
  `client.ts::fanOut()` carried the identical unbounded
  `(timeout_seconds ?? 7200) + 60`; the caller saw `fetch failed` while
  every dispatched task kept running, with nothing to poll.
- **The receipt names a `fan_out_id`, not an `execution_id`.** A batch
  is N rows sharing one id, so a single execution id could only ever
  name an arbitrary member of it. Shape:
  ```json
  {
    "status": "fan_out_timeout",
    "agent": "research-agent",
    "fan_out_id": "fo_9SxaR2mQ4tKe",
    "execution_ids": ["…", "…"],
    "task_count": 8,
    "message": "… Poll get_fan_out_result(agent_name, fan_out_id) instead of re-sending …"
  }
  ```
  `execution_ids` is **evidence, not a manifest**: a slot-starved
  subtask has no row yet, so the list can be a subset of the batch.
- **Ambiguity is redefined, not reused.** §37.2 refuses when more than
  one ROW survives, because on `/task` it cannot tell which row is the
  caller's. A fan-out stamps one `fan_out_id` on all N of its rows, so
  finding *any* row finds the batch and N survivors is the expected
  shape. The unit that must be unambiguous is therefore the **batch**:
  `pickRecentFanOut` returns nothing when more than one distinct
  `fan_out_id` survives. Same rule as §37.2 rule 2, measured on the
  right unit.
- **Status is deliberately NOT filtered.** `/chat` and `/task` require a
  non-terminal row, because a terminal one is evidence the receipt is
  unnecessary. By abort time a fan-out is normally a mix — some
  subtasks finished, others running — so requiring non-terminal rows
  would drop exactly the batches furthest along. The derived recency
  window (§37.2) is what bounds staleness.
- **Polling surface**: `GET /api/agents/{name}/fan-out/{fan_out_id}`
  (`AuthorizedAgent`), folding `schedule_executions` — where
  `fan_out_id` has been stamped on every subtask since FANOUT-001 — into
  `{status, total, completed, failed, running, results[]}`. Batch status
  is `running` while any subtask can still change, then `completed` /
  `partial` / `failed`; `partial` exists because best-effort is the
  fan-out's default policy, so a batch where four of five succeeded is
  neither a success nor a failure. Per-task status is the **execution**
  status verbatim (`queued`/`running`/`success`/…), not the dispatch
  response's two-value `completed`/`failed` pair — a live batch has to
  distinguish "waiting for a slot" from "running".
- **It reads rows, NOT the idempotency snapshot.** `routers/fan_out.py`
  stores the whole aggregated response under the call's key, which looks
  like a free receipt — but `complete()` runs only once the batch has
  finished, so the snapshot cannot answer the question a timed-out
  caller is actually asking, which is *what is happening right now*.
- **`deadline_exceeded` is absent by construction**: it is the
  dispatcher's verdict on its own outer deadline, held in memory by the
  call that timed out, and not a property of any row. This surface
  cannot observe it and does not invent it.
- **Enumeration-safe** (Invariant #8): a malformed id, an unknown id and
  one belonging to another agent are one uniform 404. The id is
  server-minted and unguessable, so this costs a caller nothing.
- **Backend counterparts**: the in-flight `409` now returns the same
  `{error, message, execution_id}` shape `/chat` and `/task` do — it was
  a bare string, so `fan_out` could not benefit from the §37.2 client
  that reads that field — and the batch id is attached to the
  idempotency claim **when it is minted**
  (`FanOutService.execute(on_started=…)`) rather than at `complete()`.
  Attaching at the end records the id exactly when nobody needs it any
  more: the window in which a concurrent duplicate arrives, and in which
  this call's own gateway gives up, is the whole run. The hook is
  best-effort — a raising hook must not fail a dispatch that is fine.
- **MCP surface** (Invariant #13): new `get_fan_out_result(agent_name,
  fan_out_id)` in `tools/executions.ts`, gated to `{self} ∪ permitted`
  like `get_execution_result` beside it; the `fan_out` tool description
  states the receipt shape and the retry asymmetry (an identical re-send
  dedupes server-side; a **reworded** one derives a different key and
  dispatches all N tasks again).
- **Out of scope**: the read-only `(scope, key) → execution_id` probe
  (#2671), which would retire the executions-scan heuristic on all three
  routes at once. It does **not** subsume this section: the snapshot it
  would read is written only at `complete()`, so it cannot report a
  batch that is still running — which is every batch a receipt is issued
  for.

### 37.4 Async Fan-Out Join + Sync Edge Adapter (#2524)
- **Status**: 🚧 In Progress (PR #2532)
- **Implements**: Issue #2524 (#1081 Phase 4)
- **Description**: A fan-out batch is joined from its execution rows so it can
  run on the durable pull queue, and callers that must block get an adapter
  instead of reading a `QUEUED` dispatch result.
- **Requirements**:
  - Every subtask row carries `fan_out_id` and the caller's `fan_out_task_id`;
    the sync aggregate is rebuilt from the rows, in input order, and the #2670
    GET exposes `task_id`.
  - A subtask row is created only when its subtask holds a `max_concurrency`
    slot. No undispatched subtask may exist as a `RUNNING` or `QUEUED` row.
  - `async_mode: true` returns `{fan_out_id, status: "accepted", total}`
    without waiting (backend and MCP `fan_out`).
  - The outer deadline bounds the wait, never the work: still-open subtasks
    (including undispatched ones) report `running`, the batch reports
    `deadline_exceeded`. With no deadline the wait covers the whole batch
    (`ceil(N / min(max_concurrency, max_parallel_tasks))` waves).
  - `fan_out`, `a2a` and `operator_response` are in `PULL_REACHABLE_TRIGGERS`;
    `a2a` and `operator_response` block on the row's terminal via
    `dispatch_and_await_terminal`, and the ent#329 receipt is never `queued`.
- **Known limits**: the not-yet-dispatched tail of a batch is held in-process
  and is lost on backend restart; `error_code` exists only on push results;
  the in-process waiter registry makes the 5s DB poll the wake path on
  multi-worker deployments.

### 37.5 The Delegation Contract, Taught Where Callers Read (abilityai/trinity-enterprise#568)
- **Status**: ✅ Implemented (PR #3240); AC6 — trinity-pm's canon citing this
  section instead of restating it — follows the merge
- **Implements**: abilityai/trinity-enterprise#568 (epic abilityai/trinity-enterprise#565,
  "duplicate-safe delegation — silence is not failure")
- **Description**: §37.1–37.4 put a receipt on every dispatch route, but
  nothing told the caller what a receipt means. In the 2026-09-08 cascade
  every duplicate dispatch was a re-send by an agent that read "could not
  confirm delivery" as "not delivered". The contract is now taught where a
  caller actually reads: the platform prompt (every agent, every turn, no
  image rebuild), the dispatch tool descriptions (every MCP client, including
  those that never see the prompt) and the receipt `message` itself (the
  moment the re-send decision is made). Instructions are not the enforcement
  — the dedupe and budget siblings in the epic are.
- **Requirements**:
  - **One text.** `DELEGATION_CONTRACT` is byte-identical in
    `services/platform_prompt_service.py` (spliced into §Agent Collaboration)
    and `src/mcp-server/src/delegation_contract.ts`; a unit test parses the
    TypeScript array and fails on any drift.
  - **What it says.** A `chat_with_*` / `fan_out` receipt (`execution_id` or
    `fan_out_id`, whatever its status: `accepted`, `queued`, `queued_timeout`,
    `fan_out_timeout`) means the work arrived and is queued, running or done.
    Never re-send because a call timed out or its delivery could not be
    confirmed. Read with `get_execution_result` / `get_fan_out_result`; to
    finish later, `set_reminder` naming the `execution_id` and end the turn;
    never report delegated work as done from a receipt. After a confirmed
    `failed` or `cancelled` outcome, re-send word for word to request a new
    attempt; if the same `execution_id` comes back (a `lease_expired` failure
    keeps replaying until its hold window ends, §10.10), `set_reminder` and end
    the turn (#3245). An error without an
    `execution_id` is checked against `list_recent_executions` before a
    word-for-word re-send. `agent_busy` means nothing ran (re-send after
    `retry_after_seconds`): since #3244 the MCP client answers it only for the
    admission 429 (`X-Trinity-Error-Code: capacity`); any other `/chat` 429 is a
    `rate_limited` result, `retryable: false`, naming the failed run from
    `X-Trinity-Execution-Id` when the backend sent one.
    `pending_approval` (ent#751): nothing ran, do not retry or route it through
    another agent. A `retryable: false` result: do what its `message` says.
    Long work: `parallel=true, async=true`; that run's end fires the target's
    `agent.task.*`, which wakes only a subscriber.
  - **Truthful today.** It names no status a dispatch route does not emit and
    promises the `agent.task.*` wake only for a parallel run — a sequential
    `/chat` emits none. (`pending_approval` is wired end to end; it reaches a
    caller once ent#753 stores gate maps.) **`replayed` is left out on purpose**, although the
    issue's acceptance criterion lists it: no dispatch route emits it until
    ent#566 ships intent-scoped dedupe (only `ask_operator` answers
    `replayed`), and the guard that checks every named status against a
    dispatch-route producer would refuse it. A replay is still covered — by
    "whatever its status" and by "an exact repeat is normally answered with the
    original" (observed live 2026-10-05: an identical repeat came back in 28 ms
    with the first call's `execution_id`, and only one task ran). When ent#566
    ships `replayed`, it adds the status to the list and to the guard together.
  - **Where it appears.** In full: `chat_with_agent` and every dynamic
    `chat_with_<agent>` tool (#846). `fan_out` and `send_message` carry the
    rule sentence and point at it. Tool names are bare (runtime-neutral,
    #1187). It adds no `###` section; §Agent Collaboration stays shorter than
    §Operator Communication and stays droppable at `PromptTier.MINIMAL`, where
    the tool description carries the same text.
  - **Fits the client.** Claude Code shows the model only the first 2,048
    characters of an MCP tool description (`CLAUDE_CODE_MAX_MCP_DESCRIPTION_LENGTH`).
    #2958 (2026-09-24) took the `chat_with_agent` description from 2,035 to
    2,424 characters — it was 1,436 during the 2026-09-08 cascade — so from then
    on Claude Code cut its `list_recent_executions` advice and "prefer
    `parallel=true, async=true`" before the model read them (other runtimes'
    MCP clients were not measured). Every description that
    carries the contract is pinned under the cap on the text the server
    publishes (2,030 for `chat_with_agent`), and mode details moved into
    parameter descriptions, which are not cut. #3245 added the
    confirmed-failure bullet: the contract budget was raised deliberately from
    1,650 to 1,730 chars (the contract is 1,720), and `chat_with_agent`'s lead
    dropped "(the primary way to use sub-agents)" to stay under the cap (it
    would publish 2,066 otherwise).
  - **Receipt text.** Every `execution_id` receipt a `chat_with_*` caller gets
    carries the same "Do not re-send: read the outcome with
    `get_execution_result(agent_name=…, execution_id=…)`" line: the
    `queued_timeout` that `chat()` and `task()` write when they give up, the 409
    replay, and the receipts the backend wrote — async `accepted` / `queued` and
    the `queued_timeout` a sync `/task` stores when its long-poll gives up —
    whose REST "poll GET …" line `runAgentChat` rewrites. Those rewritten leads
    claim nothing about liveness ("it may still be running or already done"):
    the backend stores the async receipt as the idempotency snapshot at dispatch
    and replays it while the run is live, succeeded or may still report back —
    since #3245 a run that ended `failed`/`cancelled` is not replayed, and a
    replayed answer carries `idempotent_replay: true` (§10.10). `fan_out_timeout`
    keeps its own `get_fan_out_result` line (#2670). The "concurrent-duplicate
    guard will kill mid-execution" claim the receipts and the old description
    made is gone — no such guard exists in the backend or the agent server.
- **Out of scope**: enforcement (ent#566 intent dedupe, ent#567 one retry
  layer + chain budget), `send_message`'s caller-declared key (ent#665), the
  typed outcome (ent#569), the unforwarded `chat_with_agent` `execution_id`
  (#3232), the system-scoped gate-outcome gap (#3233), the post-run 429
  labelled `agent_busy` (#3244 — since fixed, above), the async receipt replayed after a failed run
  (#3245 — since fixed, §10.10), and the trinity-pm canon pointer (AC6, post-merge).

## 38. Sequential Agent Loops (#740)

### 38.1 `run_agent_loop` MCP Tool + Backend Loop Service (#740 — Phase 1)
- **Status**: ✅ Implemented
- **Implements**: Issue #740
- **Description**: Server-side primitive for sequential bounded
  repetition of agent tasks. Complements `chat_with_agent` (single
  turn) and `fan_out` (parallel batch) with a third execution
  pattern: run a task N times in order, each iteration optionally
  using the previous response. Caller fires once, gets a `loop_id`,
  and disconnects — loop state lives in the backend.
- **Modes**:
  - **Fixed** (`stop_signal` unset): runs exactly `max_runs` times.
  - **Until** (`stop_signal` set, recommended sentinel `[[DONE]]`):
    stops early when any iteration's response contains the signal.
- **Endpoints**:
  - `POST /api/agents/{name}/loops` — start a loop. Returns
    `{loop_id, status: "queued", agent_name, max_runs}` immediately
    (fire-and-disconnect). Body: `message` (template, supports
    `{{run}}` 1-indexed and `{{previous_response}}` truncated to the
    last 2000 chars), `max_runs` (1–100, required), `stop_signal`,
    `delay_seconds` (between runs, default 0), `timeout_per_run`
    (defaults to agent's configured `execution_timeout_seconds`),
    `model`, `allowed_tools`.
  - `GET /api/loops/{loop_id}` — status + per-run summaries + last
    full response.
  - `POST /api/loops/{loop_id}/stop` — graceful stop. Sets
    `should_stop`; the current iteration finishes, the loop exits.
    Returns `{status: "stopping" | "already_done"}`.
- **MCP tools**: `run_agent_loop`, `get_loop_status`, `stop_loop`.
  Permission model (trinity-enterprise#628): an agent-scoped key reaches
  itself and its `agent_permissions` targets — the same `{self} ∪ permitted`
  edge `chat_with_agent` enforces — gated at the MCP layer at registration
  (`src/mcp-server/src/access.ts`, `TOOL_ACCESS_POLICY`); the loop-id tools
  resolve the loop's agent first. User keys are decided by the backend
  (owner/admin/shared). The REST routes hold the same line for an agent key
  used raw (trinity-enterprise#629, `dependencies.agent_may_reach`).
- **Execution model**: each iteration goes through the standard
  `task_execution_service.execute_task()` path → `capacity_manager`
  admit/slot → execute → release. Each iteration is recorded in
  `schedule_executions` with `triggered_by="loop"` and `loop_id` set
  so the dashboard/timeline shows iterations as normal execution
  rows tagged with their loop. Sequential: iteration N+1 does not
  start until iteration N's row reaches a terminal status.
- **Template substitution**: applied before each iteration.
  `{{run}}` → `"1"`, `"2"`, … `{{previous_response}}` → empty on
  iteration 1, otherwise the previous iteration's response trimmed
  to the trailing 2000 chars.
- **Stop signal check**: substring match (`stop_signal in response`)
  applied to the full response after each iteration. Recommended
  sentinel `[[DONE]]` is documentation only — the loop honors any
  user-supplied string.
- **Terminal states + stop reasons**:
  - `completed` / `max_runs_reached` — fixed mode hit `max_runs`,
    or until mode hit `max_runs` without seeing the signal.
  - `completed` / `stop_signal_matched` — until mode saw the signal.
  - `stopped` / `user_stopped` — `POST /loops/{id}/stop` triggered.
  - `failed` / `error` — an iteration's task execution returned a
    non-success terminal status; loop aborts at the failed iteration.
  - `interrupted` / `interrupted` — backend restart while running.
- **Restart recovery**: the cleanup-service startup hook re-marks
  any `agent_loops` row in `running` status as `interrupted` with
  `stop_reason="interrupted"`. Loops do not auto-resume —
  callers re-issue if needed. *(Superseded by #2523 — see §38.8.)*
- **WebSocket events**: `loop_run_completed` per iteration (carries
  `run_number`, `execution_id`, `cost`, `duration_ms`),
  `loop_completed` once when the loop exits any terminal state.
- **Storage**: two new tables in main SQLite DB.
  - `agent_loops` (id, agent_name, message_template, max_runs,
    stop_signal, delay_seconds, timeout_per_run, model,
    allowed_tools JSON, status, runs_completed, stop_reason,
    last_response, started_by_user_id, started_by_user_email,
    source_agent_name, source_mcp_key_id, source_mcp_key_name,
    created_at, started_at, completed_at).
  - `agent_loop_runs` (id, loop_id, run_number, execution_id,
    status, response, cost, duration_ms, started_at, completed_at)
    — one row per iteration; `execution_id` joins back to
    `schedule_executions`.
  - `schedule_executions.loop_id TEXT` column added for the
    timeline-tag join.
- **Out of scope (Phase 1)**: dedicated dashboard surface for loops
  (current timeline is sufficient — iterations appear as normal
  rows; a follow-up PR may add a collapse-group affordance);
  auto-resume after restart. (An earlier revision listed cross-agent
  loops as out of scope, "`agent` = self only, matching `fan_out`"; the
  shipped tool accepts `agent_name` and the permission model above is the
  rule — corrected under trinity-enterprise#628.)

### 38.2 Loop-level wall-clock deadline (#1156)
- **Status**: ✅ Implemented
- **Implements**: Issue #1156
- **Description**: A third hard stop alongside the `max_runs` iteration
  cap and the (separately tracked) cost budget: an optional total
  wall-clock deadline so a loop legally configured today (`max_runs=100`
  × `timeout_per_run` up to 2h + `delay_seconds`) cannot run for days.
- **Parameter**: optional `max_duration_seconds` (int, 1 – 604800 = 7d;
  NULL/omitted disables). Accepted on `POST /api/agents/{name}/loops`,
  persisted on `agent_loops.max_duration_seconds`, exposed via the
  `run_agent_loop` MCP tool.
- **Enforcement**: deadline measured from `started_at`; checked only at
  iteration boundaries — before starting the next run and before/after
  the inter-run delay (the `delay_seconds` sleep is capped to the
  remaining budget, never sleeping past the deadline). An in-flight run
  is never killed mid-turn, so actual overshoot is bounded by one
  `timeout_per_run`.
- **Terminal state**: expiry stops the loop with terminal status
  `stopped` and `stop_reason="deadline_exceeded"`.
- **Validation**: reject (400) `max_duration_seconds` smaller than the
  effective per-run timeout (`timeout_per_run`, else the agent's
  `execution_timeout_seconds`) — otherwise no iteration could finish
  before the deadline.
- **Observability**: `GET /api/loops/{loop_id}` returns
  `max_duration_seconds` and a computed `elapsed_seconds` (from
  `started_at` to `completed_at` or now); the Loops UI shows the
  deadline + elapsed when set.
- **Out of scope**: interrupting an in-flight run mid-turn; persisting
  elapsed across a backend restart (loops do not auto-resume).

### 38.3 Loop-level cost budget (#1155)
- **Status**: ✅ Implemented
- **Implements**: Issue #1155
- **Description**: An optional per-loop USD spend ceiling — a fourth hard
  stop alongside `max_runs`, the deadline (#1156), and `stop_signal`. A
  `max_runs=100` loop on an expensive model previously had no cost bound.
- **Parameter**: optional `max_cost_usd` (float, `gt=0`, no upper cap so
  sub-cent budgets are allowed; NULL/omitted disables). Accepted on
  `POST /api/agents/{name}/loops`, persisted on
  `agent_loops.max_cost_usd`, exposed via the `run_agent_loop` MCP tool.
- **Enforcement (iteration-boundary gate)**: the runner accumulates each
  completed run's cost in memory and, *before starting the next run*,
  stops the loop once accumulated cost meets/exceeds the budget. Checked
  *after* the deadline check. Only finite, positive costs accumulate; a
  NaN/inf cost is ignored (so it can't poison the accumulator); a
  NULL/unknown cost counts as **0** (fail-open per AC — `max_runs` still
  bounds the loop) and emits one `logger.warning` per such run when a
  budget is active.
- **Honest semantics (not a mid-run hard cap)**: the current run always
  finishes, so one run — **including the first** — can overshoot the
  budget by any amount. The gate is "checked between runs"; an in-flight
  run is never killed mid-turn.
- **Precedence (boundary-only)**: per iteration the order is
  `user_stopped` → `deadline_exceeded` → `budget_exhausted` → run →
  `stop_signal_matched`; natural exit `max_runs_reached`. `budget_exhausted`
  fires *only when a next iteration would start over budget* — a run that
  crosses the budget but is also the final `max_runs` run or matches
  `stop_signal` yields those reasons instead.
- **Terminal state**: terminal status `stopped` with
  `stop_reason="budget_exhausted"`.
- **Observability**: `GET /api/loops/{loop_id}` returns `max_cost_usd` and
  a `total_cost` **computed on read** as the sum of `agent_loop_runs.cost`
  (NULL→0; `0.0` for a zero-run loop — no stored column to drift); the
  Loops UI shows spend / budget when set.
- **Out of scope**: mid-run cost interruption (would need streaming cost
  callbacks the runtime doesn't expose); a stored `total_cost` column;
  stopping when cost is unknown (contradicts the fail-open AC).
### 38.4 No-progress / doom-loop detection (#1157)
- **Status**: ✅ Implemented
- **Implements**: Issue #1157
- **Description**: A loop feeding `{{previous_response}}` forward can get
  stuck re-emitting the same response every iteration, burning the entire
  remaining `max_runs` budget while making zero progress (the classic
  autonomous-agent "doom loop"). Iteration caps don't catch it. Detect it
  by fingerprinting each successful run's response and stopping once K
  consecutive runs are identical.
- **Parameter**: optional `no_progress_threshold` (int; `0` disables;
  **default 3** for new loops; `1` rejected → 422, since "repeated
  identical" needs ≥2). Accepted on `POST /api/agents/{name}/loops`,
  persisted on `agent_loops.no_progress_threshold` (nullable — **NULL ⇒
  disabled** so loops created before this change keep today's behavior),
  exposed via the `run_agent_loop` MCP tool and the Loops UI.
- **Detection**: SHA-256 of the **full** response text normalized by
  collapsing whitespace runs to single spaces and stripping
  (`" ".join(text.split())`) — preserves word boundaries (`"foo bar"` ≠
  `"foobar"`); empty / None / whitespace-only all normalize to one
  fingerprint (repeated empty output IS a doom loop and counts). Counter +
  last-fingerprint are **runner-local** (no per-run persistence). **Exact-hash
  only** — no fuzzy/semantic similarity (out of scope; would need an LLM
  judge).
- **Terminal state**: stops the loop with terminal status `stopped` and
  `stop_reason="no_progress"`.
- **Precedence**: `stop_signal_matched` wins (checked first in the success
  branch); a pending `user_stopped` or passed `deadline_exceeded` also
  outranks `no_progress` (re-checked before the no-progress break) — an
  explicit operator Stop or deadline must never be relabeled "no progress".
- **Known limitation / mitigation**: a loop that legitimately repeats an
  identical confirmation while making external progress will be stopped.
  Mitigated (not solved) by the `0`-to-disable escape, the MCP tool /
  UI helper text, and the default-on behavior-change note — NULL⇒disabled
  shields in-flight loops.
- **Out of scope**: fuzzy/semantic similarity; progress-identity vs
  response-identity (a tool-call/external-effect fingerprint); persisting
  the fingerprint/counter; retro-applying detection to in-flight loops.

### 38.5 Configurable Loop Failure Policy (#1167)

**Description**: A per-loop policy controls what happens when an iteration
fails. Default is fail-fast (backward compatible); `continue` mode tolerates a
failed iteration and proceeds, bounded so a fully-broken agent still terminates.

- **FR-1 — `on_failure`**: `abort` (default — first failed iteration ends the
  loop as `failed`/`stop_reason=error`, current behavior) or `continue`.
- **FR-2 — `max_consecutive_failures`** (default 3, range 1–100): in `continue`
  mode the loop aborts as `failed` with `stop_reason=max_consecutive_failures`
  once this many iterations fail in a row; a success resets the streak.
- **FR-3 — Both failure surfaces** honored: a raised exception from
  `execute_task` AND a non-success `TaskExecutionResult` (TIMEOUT / AGENT_ERROR
  / CIRCUIT_OPEN / AUTH). Each failed iteration finalizes its `agent_loop_runs`
  row as `failed`, then (continue mode) the loop proceeds to the next run.
- **FR-4 — Terminal status**: a continue-mode loop that reaches `max_runs` (or
  matches its stop-signal) with ≥1 tolerated failure finalizes as
  `completed_with_errors`; the `failed_runs` count is surfaced on the loop row
  and API/UI.
- **FR-5 — `{{previous_response}}`**: carries the last *successful* response — a
  failed iteration does not overwrite it.
- **FR-6 — Plumbed through all surfaces** (Invariant #13): `agent_loops` schema
  + migration, `POST /api/agents/{name}/loops`, MCP `run_agent_loop`, and the
  Loops panel UI. Unset = `abort`, a strict no-op for existing callers.

---

### 38.6 Per-run timeout is bounded by the agent's own ceiling (ent#338)
- **Status**: ✅ Implemented
- **Implements**: trinity-enterprise#338
- **Description**: `agent_ownership.execution_timeout_seconds` is the per-agent
  ceiling, and **nothing downstream re-applied it** for loops:
  `task_execution_service` reads the cap only when the caller passed no
  `timeout_seconds`, so an explicit `timeout_per_run` went straight to dispatch.
  A loop could therefore run iterations *longer* than the ceiling its owner set —
  a bypass rather than a number displayed wrongly, and one that multiplies,
  since `max_runs` reaches 100.
- **Behaviour**: `POST /api/agents/{name}/loops` refuses `timeout_per_run > cap`
  with **400** and a structured `detail`
  (`error: "loop_timeout_exceeds_agent_cap"`, `agent_cap_seconds`,
  `requested_seconds`) so a UI can show the real bound instead of guessing.
  Equal to the cap is allowed.
- **Refuse, not clamp** — mirroring #929 for schedules, the closest sibling
  (explicit, human-set config). ent#458 puts these guardrails on screen *before*
  Start, so a silent clamp would begin a loop whose bounds differ from the ones
  the user was shown. Reminders (§10.14, #1296) clamp instead, deliberately: there
  the timeout comes from an agent's own mid-turn request with no human reading a
  form.
- **Ordering**: the cap check runs **before** #1156's deadline comparison, so
  that comparison can never quote a per-run timeout the caller is not allowed to
  have. Pinned in `tests/unit/test_ent338_loop_timeout_cap.py`.
- **Fail-open on an unreadable cap**: a settings-read failure skips the check
  rather than blocking the loop. This is a resource ceiling, not a security
  gate, and the pre-ent#338 behaviour was no check at all — so degrading to that
  on a DB blip costs nothing that was not already true, while failing closed
  would take loops down whenever the settings read did.

### 38.7 Loops in the Workspace — run and watch from chat (ent#458)
- **Status**: ✅ Implemented (AC #3 deferred — see below)
- **Implements**: trinity-enterprise#458
- **Description**: A workspace user starts, watches and stops loops from the
  conversation they belong to. A collapsed strip above the composer stays quiet
  until an agent in this chat is looping, then shows each participating agent's
  active loops, how much of each guardrail is left, and a Stop that is always
  available.
- **No new backend surface.** ent#458 scopes this to the **platform-authenticated
  door** (ent#78's auth-path invariant), so the panel calls the existing operator
  loop endpoints with the operator's own JWT. An external client holding a portal
  token never mounts it — hidden, not disabled, because a disabled control
  advertises a capability that credential can never satisfy.
- **Guardrails are visible before Start** (AC #1): the form shows the run limit
  and cost budget as fields, and states the self-stopping defaults it does not
  ask about (`no_progress_threshold`, `max_consecutive_failures`). Those values
  mirror `models.StartLoopRequest` and are **pinned against it** by
  `portalLoops.spec.js`, since they are cross-language and cannot be imported.
  `max_runs` is deliberately excluded from that mirror: it is REQUIRED on the
  server, so the form's `10` is a suggestion, and pinning it as a "default"
  would enshrine a fiction.
- **Honest terminal words** (AC #3's vocabulary, applied to the live panel):
  `stop_reason` is never flattened to "Stopped" — cost budget, time limit,
  no-progress, agent-reported-done, user-stopped and max-runs-reached are six
  different situations with six different next actions, and `max_runs_reached`
  reads as **Done** rather than "Stopped" on both the completed and stopped rows.
- **Headroom reports `null` for a guardrail that was never set**, never 0% or
  100%: "no budget" and "budget untouched" are different facts and a bar drawn
  at either extreme asserts the wrong one. An overshoot clamps to the end of the
  track, because the runtime lets the current run finish and cost can legitimately
  exceed its budget (§38.3).
- **Live, degrading to poll** (AC #4): loop events are already broadcast
  fleet-wide and the Workspace runs inside the same app shell, so the existing
  global WebSocket carries them — the one handler now routes each event to
  **two** stores, the operator one filtered to the agent on Agent Detail and the
  workspace one filtered to the chat's participants (the `reportsStore` +
  `fleetReportsStore` shape, #918). A 12s backstop poll runs **only while
  something is active**, so an idle tab issues no traffic, and an unknown status
  is treated as NOT active so the panel can never sit claiming work is in flight
  forever.
- **Partial failure keeps the data**: one unreachable agent in a room degrades to
  "this list may be incomplete" rather than blanking the panel (#2382's rule).
- **State**: `stores/portalLoops.js`, participant-scoped — deliberately a second
  store rather than a reuse of the agent-at-a-time `stores/loops.js`, which the
  operator panel owns; a shared singleton would have each surface clearing the
  other's list on navigation (the `skillsLibrary` vs `skills` split, ent#263).
- **AC #3 (loop history)** landed with ent#525: a loop run is one execution
  kind (`loop`) in the rail's Work tab — *Now* and *Earlier* — and there is
  no parallel surface (core-agent §5.21).

### 38.8 Loops survive a backend restart — terminal-driven advance (#2523)
- **Status**: ✅ Implemented
- **Implements**: Issue #2523
- **Description**: the `agent_loops` row is the loop. Each iteration is advanced
  from its execution's terminal, and a `delay_seconds` pause parks the loop on
  `agent_loops.next_run_at` for the due-loop sweep to bring back. A restart no
  longer marks loops `interrupted`: the cleanup-service startup hook
  (`LoopService.reconcile_after_restart`) leaves parked loops and loops with a
  live execution alone, advances a loop whose execution already ended, and re-arms
  a loop that lost its dispatch. This supersedes §38.1's restart-recovery bullet.
  Full flow: [run-agent-loop.md](../feature-flows/run-agent-loop.md#restart-recovery-2523--loops-now-resume).

### 38.9 Idle cost of the due-loop sweep (#3436)
- **Status**: ✅ Decided — no change
- **Implements**: Issue #3436
- **Description**: the due-loop sweep (§38.8) runs every 5–6s in every backend
  worker whether or not any loop exists. With no loop parked, each tick is one
  index seek on `idx_loops_next_run` that returns no rows — about 6 µs per query
  and roughly 15,700 queries a day per worker, as measured on a development
  database. That cost is accepted.
- **Deliberately not gated.** Skipping the read while no loop is parked would add
  arm/disarm state to loop recovery, and a loop parked by a stuck worker would not
  be picked up until that worker was respawned. Today any worker's next tick picks
  it up.
- **Other loop-table reads on an idle instance**: the once-per-worker boot
  reconcile (§38.8), and one indexed point read per execution terminal asking
  "is this a loop run?" — see
  [run-agent-loop.md](../feature-flows/run-agent-loop.md#who-reads-the-loop-tables-unasked-3436).


### 10.18 A schedule can deliver its output into a Workspace conversation (trinity-enterprise#498)
- **Status**: ✅ Implemented (2026-09-07)
- **Requirement ID**: SCHEDULE_WORKSPACE_DELIVERY
- **GitHub Issue**: abilityai/trinity-enterprise#498
- **Journey**: J11 — *a companion's brief reaches me where I already work, without
  me asking* (`tests/journeys/catalog.yaml`, harness abilityai/trinity#2565)
- **Description**: `agent_schedules` gains one nullable column,
  `deliver_to_workspace_email`. When set and the schedule fires, the execution's
  output lands as a new turn in that person's **Main** Workspace chat with the
  agent (§5.23). Absent → today's behaviour, byte-for-byte. **API and MCP only
  this cut**: no schedule-form toggle.
- **Why this is the most visible piece of Tandem.** A role companion's daily
  brief is a scheduled playbook call whose output has to reach one primary human
  where they already work. Until now every scheduled run terminated in an
  execution row — the operator's surface — and a person who is not the operator
  never saw it.
- **Almost all of it already existed.** `channel_completion_report` has resolved,
  persisted and effect-guarded a portal-bound completion since ent#457, and
  `report_completion` is trigger-agnostic: `schedule` is deliberately **not** in
  `INLINE_CHANNEL_TRIGGERS`, because a scheduled run has no surface that already
  answered. What was missing was only that a scheduled execution row never
  carried `source_channel='portal'`.
- **The stamp is written backend-side, and that is forced.** The scheduler
  creates the execution row itself and always sends `execution_id`, so
  `execute_task`'s channel-persisting branch (`if not execution_id:`) can never
  run for a cron fire — passing the columns as kwargs would be silently inert
  (the #2426 class). The scheduler is also a separate process that cannot import
  the portal package, so it cannot resolve *which* session. So the scheduler
  carries the **email**, and `POST /api/internal/execute-task` resolves the Main
  session and stamps the pre-created row **before** dispatch.
- **The destination is Main** (ruled 2026-09-06, decision 6b), reached through
  `client_portal.service.ensure_main_session` — the same landing rule an
  agent-initiated message and an ask outside a chat already use, so a brief is
  not a fourth thing that decides where to land. An explicit session id still
  wins wherever one exists.
- **Access is checked against where the message will land**, not against a
  broader notion of permission: `agent_on_roster(agent, email, include_owned=True)`
  — the Workspace's own roster (shared ∪ owned). `email_has_agent_access` was
  rejected because it admits any admin, and an admin who neither owns the agent
  nor is shared it cannot open that thread, so a brief delivered there would be
  invisible. A blocked client (`is_client_blocked`) is refused for the same
  reason.
- **Addressing someone else needs ownership** (review finding). Schedule creation
  is `assert_agent_access` — owner OR shared OR admin — so without a gate any user
  merely shared on an agent could schedule a recurring message, with a prompt of
  their choosing, into a colleague's Main chat, where it renders as an ordinary
  turn from the agent (`ensure_main_session` creates the thread if absent).
  ent#457's "a portal session belongs to exactly one client, so there is no third
  party for an `allow_proactive` bit to protect" does NOT carry over: here the
  schedule's author need not be its recipient. The rule is *address yourself
  freely, address anyone else only as the owner* — which leaves the common
  self-service case open to a shared user. Enforced on **both** the create and the
  update path (create-only would be a formality) and fail-closed on an unreadable
  ownership read.
- **A bad target is a visible failure, never a silent no-op** (AC 5). An unknown
  address, a revoked share or a blocked client **refuses the dispatch** and
  writes a FAILED terminal on the pre-created row naming the reason
  (`workspace_delivery_target_unreachable`). Running the turn anyway would spend
  the tokens and put the answer somewhere nobody can read; failing before the
  spend is both cheaper and louder.
- **At-most-once per fire is inherited, not rebuilt.** `report_completion`'s
  `effect_guard` is keyed on the execution id, and a fire is one execution — so a
  re-delivered fire posts once by construction (#1083's rule).
- **Never interleaved with an in-flight turn** (C9). The portal delivery leg
  waits, bounded, on the ent#286 in-flight marker for that session before writing,
  then writes regardless — the report is never dropped, only deferred. This
  narrows the pre-existing ent#457 ambiguity (`PortalConversation` detects a reply
  by an assistant-row count delta, so a row landing mid-turn can be read as that
  turn's answer) for every portal report, not only scheduled ones. The complete
  fix needs a per-row discriminator `enterprise_portal_messages` does not carry.
- **Delivery is durable, not live-pushed.** The Workspace does not poll thread
  history, so the brief appears on the next load or thread switch — acceptable at
  daily cadence, and stated rather than implied.
- **Rateable like any agent message** (#366) by construction: it is an ordinary
  `assistant` row in that session, so ent#366's visibility rule already admits it.
- **Not this issue**: rooms as a destination and agent-initiated `post_to_room`
  (both trinity-enterprise#442), and a schedule-form toggle.
- **Flow**: `docs/memory/feature-flows/schedule-workspace-delivery.md`

- **Readiness gate (trinity-enterprise#689)**: a cron fire of a seat-delivery schedule on a
  companion (`x-role`) whose owner stamp is not `ready` is recorded as a `skipped` execution
  with the reason and not dispatched — manual, webhook and retry runs are not gated, and every
  ambiguity fires. See [core-agent.md §5.36](core-agent.md).

### 10.19 A schedule that names a user can write that user's memory (trinity-enterprise#637)
- **Status**: ✅ Implemented (2026-09-21) — OSS-core, on the same line as §10.18 and MEM-001
- **Requirement ID**: SCHEDULE_SEAT_MEMORY
- **GitHub Issue**: abilityai/trinity-enterprise#637 (operator ruling R26, 2026-09-15)
- **Journey**: extends J11 (§10.18)
- **Description**: A role companion's proactive brief is a scheduled run, and until
  now a scheduled run could not touch an individual user's memory — `write_user_memory`
  refused every `triggered_by='schedule'` execution, so a brief could not carry the
  open loops and commitments that make the next brief better than the last. That
  mechanical gap is what forced "one agent per seat"; the framework's rule is that
  separate agents are for separate *work*, not separate people. Now a schedule that
  names a user (§10.18's `deliver_to_workspace_email`, the **same field** — no second
  address) runs as that seat: the run **reads** the seat's MEM-001 memory and may
  **write** it through the one existing boundary.
- **The seat is the delivery address, read off the execution row, never sent by the
  agent.** §10.18's `resolve_and_stamp` already writes `source_channel='portal'` +
  `source_channel_client=<email>` onto the pre-created row before dispatch, after
  the roster and block checks. `services/schedule_seat_memory.seat_for_execution`
  returns that client for a `schedule`-triggered row and nothing for any other
  trigger; `routers/public_memory.py` accepts the write for exactly that case.
  `source_user_email` is deliberately **not** stamped: `client_portal/work` reads it
  as "mine" and two stream-ownership checks key on it, so a seat run would appear
  as work the person started. A run with no named address has no seat and is
  refused as today (AC 5 — behaviour unchanged for every other schedule).
- **The run reads before it writes.** `write_user_memory` is whole-blob replace
  ("read → update → write"), so a run that could write but not see the current
  notes would erase them. The internal dispatch composes a caller prompt for the
  seat — the MEM-001 memory block (`format_user_memory_block`) plus a short
  seat-memory instruction — and passes it as `execute_task(system_prompt=…)` on
  both the sync and async branches, only when the §10.18 stamp succeeded. The
  public-channel persona prompt (#1205) is NOT folded in: a brief is not a public
  surface.
- **One run, one seat** (AC 4) by construction: the seat is the single
  `source_channel_client` on the row, and memory is keyed `UNIQUE(agent_name,
  user_email)` — a companion serving several seats runs one schedule per seat and
  each run can only reach its own.
- **One live scope at a time** (#4121). The write is refused `memory_turn_ambiguous`
  while another live turn on the agent resolves to a different scope, so two seats
  briefed at the same time cannot save until one ends: stagger the schedules. A run
  that is not running is refused `memory_turn_not_live`.
- **The same gate as chat, not a back door** (AC 2). There is one write boundary —
  `POST /api/agents/{name}/user-memory` → `db.write_user_memory_agent_notes` — and
  the seat case is a second *resolver* of "which user", not a second writer. The
  ent#419 anti-poisoning screen, when it lands, goes on that boundary and covers
  scheduled writes without a second edit. ent#419's third layer (write history
  with rollback) is built **here**, for every write through the boundary, because
  AC 3 needs it.
- **Visible and undoable** (AC 3). Every agent-notes write records a
  `public_user_memory_writes` row (previous + new notes, execution id, trigger,
  schedule id, time). The person sees, in the Workspace agent details, what the
  agent remembers about them and which scheduled runs changed it (schedule name,
  when, run) — `GET /api/enterprise/client-portal/agents/{name}/memory` — and can
  undo the latest write (`POST …/memory/writes/{id}/undo`): the notes revert to
  what they were before that write and the row is marked undone. Undo is
  latest-first (a 409 names the later write), so a revert never silently discards
  a change the person has not seen. Roster-scoped, the viewer's own memory only.
- **Not this issue**: the memory redesign (R24) and the full Workspace memory
  surface (trinity-enterprise#78); ent#419's screening and envelope.
- **Flow**: `docs/memory/feature-flows/schedule-workspace-delivery.md` (seat-memory section)
