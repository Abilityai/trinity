# Feature Flow: Unified Executions Dashboard (EXEC-022 / #18)

> Fleet-level view of all agent task runs — filtering, live stat cards, real-time updates.

> **Updated 2026-10-23 (#3451):** the list keeps what the reader loaded. While the panel is
> mounted, the 30 s poll and the WebSocket refresh re-read every row on screen (pages of ≤200,
> the route's cap) instead of replacing it with page one; every read asks for one row past its
> window so `hasMore` is read, not guessed; one read at a time — a refresh asked for during a
> read runs once after it — and a filter change outranks an in-flight read. The list card is the tab's
> `BoundedRegion` (it scrolls inside the window, never the page), and "N running now" moved
> into the "N shown" row so a run starting no longer pushes the list down.

> **Updated 2026-06-09 (#1109):** Frontend IA refactor only — backend unchanged. The
> standalone `/executions` page was deleted; its content now lives in
> `components/ExecutionsPanel.vue`, rendered as the **"Executions" tab** of
> `views/Operations.vue` (`/operations?tab=executions`). `/executions` is now a redirect.
> The NavBar running-count badge was removed.

## UI → API → Database

```
/operations?tab=executions → Operations.vue → ExecutionsPanel.vue (v-if Executions tab)
  (legacy /executions redirects here; per-execution detail route unchanged)
  ├── onMounted → store.startPolling(30000)   [tears down onUnmounted / on tab leave]
  │     ├── refresh({keepLoaded: false}) → page one (limit 51) + GET /api/executions/stats
  │     └── every 30 s → refresh() → re-reads the loaded window (#3451; during a read: once, after it)
  ├── WS agent_activity event (a run's chat_start activity, at its start and at its end)
  │     └── store.handleWebSocketEvent() → refresh() [only while the panel is mounted; during a read: once, after it]
  ├── filter change → store.setFilter(key, value) → refresh({keepLoaded: false}) + the list scrolls to its top
  └── load more → store.loadMore() → GET /api/executions?offset=N&limit=51
```

## Backend

### Router: `routers/executions.py`

Two endpoints, `/stats` registered before `""` to prevent FastAPI treating the literal
string `"stats"` as an execution ID path param.

**`GET /api/executions/stats`**
- Validates `hours` against `{0, 1, 6, 24, 168, 720}` (0 = all-time); invalid → 24
- Calls `accessible_agent_names(current_user)` → `None` (admin) or list
- Optional `agent` param narrows to a single agent via `_narrow_to_agent()`
- Returns `FleetExecutionStats`

**`GET /api/executions`**
- Same access control pattern
- Validates `status` against `_VALID_STATUSES`, `triggered_by` against `_VALID_TRIGGERS`
- `limit` clamped 1–200, `offset` ≥ 0
- Returns `List[FleetExecutionSummary]`; the store asks for one row past its window and sets `hasMore` when that row comes back (#3451)

### DB: `db/schedules.py:ScheduleOperations`

**`get_fleet_executions(agent_names, *, status, triggered_by, hours, search, limit, offset)`**
- `agent_names=None` → admin path (no agent filter)
- `agent_names=[]` → non-admin with zero accessible agents → returns `[]` immediately
- Builds `conditions` / `params` lists dynamically; joins with `AND`
- `hours=0` skips the `started_at > ?` time filter (all-time)
- `search` matches `message LIKE ?` (prefix `%…%`)
- Selects: id, schedule_id, agent_name, status, started_at, completed_at,
  duration_ms, message, triggered_by, context_used, context_max, cost,
  `SUBSTR(error, 1, 200)` as `error_summary` (only for failed/error rows),
  source_user_id, source_user_email, source_agent_name, model_used,
  fan_out_id, business_status, validation_execution_id, queued_at

**`get_fleet_execution_stats(agent_names, hours)`**
- Single-pass conditional aggregation — windowed and live counts in one query
- `time_cond = "started_at > ?"` when `hours > 0`, else `"1"` (always true)
- `time_params = [iso_cutoff(hours)] * 4` repeated for 4 windowed CASE expressions
- `running_count` and `queued_count` use unconditional CASE (always live, not windowed)
- `success_rate` computed in Python: `round(success_count / total * 100, 1)` (0 when total=0)

### Access Control Helper

`services/agent_service/helpers.py:accessible_agent_names(current_user)`
- `admin` role → returns `None` (no SQL filter, sees all)
- Non-admin → returns `[a["name"] for a in get_accessible_agents(current_user)]`
- Shared by `routers/executions.py` and `routers/fleet.py`

## Frontend

### Store: `stores/executions.js`

| State | Type | Description |
|-------|------|-------------|
| `rows` | `ref([])` | The loaded window: page one plus every Load more, each row once |
| `stats` | `ref(null)` | `FleetExecutionStats` object |
| `loading` | `ref(false)` | `fetchExecutions` in flight |
| `statsLoading` | `ref(false)` | `fetchStats` in flight |
| `hasMore` | `ref(false)` | The last read got the extra row it asked for (#3451) |
| `filters` | `ref({...})` | `{ agent, status, triggered_by, hours: 24, search }` |

Key behaviours:
- `refresh({ keepLoaded = <panel mounted> })` runs `fetchExecutions({ keepLoaded })` + `fetchStats()` in `Promise.all` (parallel). `keepLoaded` re-reads `max(50, rows.length)` rows from the top via `_readTop` (pages of ≤200, de-duplicated by id — the route pages by offset with no tiebreak) and replaces `rows` only once the whole window has landed (#3451)
- `startPolling(30000)` marks the list live, reads page one (a new mount opens at the top), then sets a 30 s interval of `refresh()`
- `stopPolling()` marks the list not live, so WebSocket triggers stop reading it
- `_listGen` (#3451): every replacing read takes a generation; a read or Load more that lands after a newer one began is dropped, so a filter change outranks a poll in flight. The list reads go through `utils/boundedHttp.js::http` (30 s): the poll, the WS refresh, Refresh and Load more all wait on `loading`, so an unbounded read that never settled would freeze the list
- `refresh()` asked for while a read is in flight (the poll, a WS trigger, the panel's refresh after a Stop) sets `_refreshQueued` and runs ONCE when that read lands (`_readLanded`), on the window the reader has then — never racing a Load more, never dropped, a burst collapsing into one; a new query (`keepLoaded: false`) never waits. `stopPolling()` clears the queue
- `handleWebSocketEvent()` refreshes only while the panel is mounted
- `runningCount` computed from `stats.value?.running_count ?? 0`

### Component: `components/ExecutionsPanel.vue`

> Extracted from the deleted `views/Executions.vue` (#1109). No `<NavBar/>`, no
> `min-h-screen`/`<main>` wrapper; keeps its own `max-w-7xl mx-auto` root. The page
> `<h1>Executions</h1>` was dropped — the Live/Polling status dot + Refresh button live
> in a small toolbar. Same lifecycle: `onMounted → store.startPolling(30000)`,
> `onUnmounted → store.stopPolling()` (polling tears down when the tab is left), plus the
> WS-refresh guard. Rendered as the "Executions" tab inside `views/Operations.vue`.

- Live status dot uses `isConnected` from `useWebSocket()` — green when WS connected,
  yellow-pulse when polling fallback
- Success rate card uses threshold ladder: ≥90% success, ≥75% warning, ≥50% urgent, <50% danger
- "N running now" (`data-testid="executions-running"`) appears in the "N shown" row when `store.runningCount > 0` — a fixed-height row, so it never moves the list (#3451; it was a strip above the list)
- The list card is the tab's `BoundedRegion` (rows, their states and Load more scroll inside it); a `deep` watcher on `store.filters` scrolls it to the top on a new query
- Status filter includes all 7 values: running, queued, success, failed, error, cancelled, skipped
- Trigger filter includes all 10 values: schedule, manual, chat, session, agent, mcp, public, webhook, fan_out, loop (#1150 — must stay a subset of `_VALID_TRIGGERS`; drift-guarded by `tests/unit/test_fleet_executions.py`)
- Search debounced 300ms
- Stop button calls `/api/agents/{name}/schedules/stop-execution/{id}`, falls back to detail navigation

### NavBar: `components/NavBar.vue`

- The dedicated Executions link + running-count badge were **removed** (#1109). NavBar no
  longer imports `useExecutionsStore` or seeds `fetchStats()` in `onMounted`.
- The running-count signal now lives ONLY inside the Executions tab — the "N running now"
  count in the "N shown" row, driven by `store.runningCount` (see `ExecutionsPanel.vue`).
- The single NavBar "Operations" badge counts only operator-queue + notifications (urgency
  signal), not running executions.
- The agent filter still uses `agentsStore`, now fetched once at the `Operations.vue`
  container level.

## WebSocket Integration

`utils/websocket.js` → `handleMessage()` default case:
```js
if (data.type === 'agent_activity') {
  executionsStore.handleWebSocketEvent(data)
}
```

Store handler refreshes when a run starts or ends (#4813): every dispatch (chat, task or
scheduled) opens a `chat_start` activity and the run's end closes that same activity, so
`chat_start` in any state is the trigger. Only while the panel is mounted (the socket feeds
this store on every operator page, #3451); a burst during a read collapses into the one
refresh that follows it.

Socket-driven refreshes are paced: at most one per 2 s. The first event after a quiet spell
refreshes at once, and the events inside the window collapse into one refresh at its end. A
refresh also reads `/api/executions/stats`, which aggregates the whole executions table, and
a busy fleet sends two events per run. A run that never reaches dispatch (refused at
admission, cancelled while queued) sends no event, so the list shows it at the 30 s poll.

## Whose Executions a Viewer Sees (trinity-enterprise#875)

`GET /api/executions` (and the per-agent list, detail, log, schedule history, live stream, running list, queue, fan-out status and `GET /api/activities/timeline`) narrow to the **caller's own executions** (`source_user_id`) on an agent they only hold a share on; on an agent they own, as an admin, or with a system, ops or connector key, every row. An agent's key reads every row on its own agent and on an agent of the same owner that it may call; on any other agent it reads the executions its owner started, as a person the agent is shared with does (trinity-enterprise#1844). By id it also reads a run its own agent dispatched there with that same key, which a member's or a delegated turn records under that person; not one dispatched before the agent's key was replaced or the agent renamed. The narrowing is in the WHERE, before the LIMIT/OFFSET and before the `search` LIKE, so another person's busy day cannot push the caller's own turns off the list and a search cannot reach their text. Rows with no user id (scheduled, Slack, Telegram, VoIP, public-link and legacy turns) are not a share holder's own and are hidden. A row that is not theirs answers the same 404 as an unknown id. Aggregates (`/stats`, `/timeline`) carry counts and cost, no text, and are unchanged. The container's shared state (`/chat/history`, `/activity`, `/logs`) cannot be split by user, so a share holder gets 403 `owner_tier_path` there (their own conversations are under `chat/history/persistent`). Helpers: `dependencies.agent_viewer_tier`, `viewer_row_scope`, `row_is_viewers`; fleet reads use `services/agent_service/helpers.viewer_own_rows`. See [security.md §5d](../architecture/security.md).

**An agent key narrowed by a running turn is told so (trinity-enterprise#978).** An agent's key is narrowed the same way while a turn that is a person's (shared, seated, a member's, delegated) or a visitor's runs on its agent. The rule looks at the turns that run when the call arrives. The narrowed view also holds, while only the person's own conversation with the agent runs, their Workspace turns (`dependencies.acting_person_view`; those rows carry an email and no user id) and, in a member's turn, the scheduled runs of the member's agent by status and times only (`SCHEDULED_RUN_STATUS_FIELDS`), in the agent's run list and a schedule's run list. The decision is made in one `request_memo.scope()`, so a read reads and rates the running turns once. Every response computed under that view carries `X-Trinity-Read-Narrowed` (`turn_person`, `running_turn`, `unverified` or `shared_reply`), on a full list, an empty list, a detail read and a 404 alike, and the MCP read tools show it as `narrowed: {code, message}`. The dashboard never shows it: a signed-in person is not narrowed by a running turn.

**In a turn whose reply other people may read, the key lists no runs.** In a room, a group thread or a voice session, in work handed on from one of them, and in a run of a schedule somebody else gets the results of, every read of runs with the agent's key is empty or answers 404 while that turn runs, with the code `shared_reply` (`turn_tier_service.reply_is_shared`, asked in `dependencies._acting_turn_narrowing`). The turn still opens by id its own run and the runs it started, and a later message in the same room opens the result, without the log, of a run the same person started from that room. Ending a run, and who a schedule's switch or webhook is recorded for, still follow the turn's person. Because the platform cannot tell which running turn sent a call, the person's own chat with that agent lists no runs either until the room's turn ends; a voice session on the agent's page lists none. The owner and admins are not covered: in their turn the key reads every run, in a room too. See [security.md §5d](../architecture/security.md).

**A turn still reads itself and what it started (#4173).** An agent's key acting in a running turn whose reads are narrowed reads by id that turn's own execution and the runs it started (detail, log, live stream, the fan-out batch), whatever the narrowed view shows. `dependencies.acting_turn_reach` decides it before the row is read; `row_is_acting_turns` compares the row's `source_agent_name` and `continues_execution_id` with the caller's agent and the turn's link. A wake reads the runs of the turn it continues. All of it holds only while every share turn running on the agent is the same person's (turns with no person count as one group; merge-train ruling 2026-11-30): while another person's turn overlaps, the id opens nothing. One exemption (trinity-enterprise#1622): a turn rated for a person seated on the agent, a member's and a delegated one keep their reads by id (these, and the #4818 result read below) while every other held turn running there is a platform person's, shared or seated; a running turn with no platform person (a visitor's, an email-only client's) closes them as before, and a seated turn running still closes a shared person's and a visitor's. The lists stay narrowed (`GET /api/agents/{name}/executions?include_started_by_turn=true` adds the runs these rules already open by id; the MCP server sends it to find the run of a call that outlived its wait), `terminate` keeps its rule, and a granted read keeps the `X-Trinity-Read-Narrowed` header. See [security.md §5d](../architecture/security.md).

## Models

**`FleetExecutionSummary`** (`models.py`): id, schedule_id, agent_name, status,
started_at, completed_at, duration_ms, message, triggered_by, context_used,
context_max, cost, error_summary, source_user_id, source_user_email,
source_agent_name, model_used, fan_out_id, business_status,
validation_execution_id, queued_at.

**`FleetExecutionStats`** (`models.py`): total, success_count, failed_count,
running_count, queued_count, total_cost, success_rate, hours.

## Testing

**Prerequisites**:
- [ ] Trinity running locally (`./scripts/deploy/start.sh`)
- [ ] At least one agent with completed schedule executions in the DB
- [ ] Admin user + at least one non-admin user configured
- [ ] Backend API accessible at `http://localhost:8000`

**Test Steps**:

### 1. Admin sees all executions
**Action**:
- Log in as admin, navigate to `/operations?tab=executions` (or `/executions`, which redirects there)

**Expected**: All agents' runs appear; stat cards show non-zero totals

**Verify**:
- [x] Total count in stat card matches row count across all agents — verified 2026-05-15 with seeded data (32 in 24h window, stats card matched list)
- [x] "N running now" count matches `running_count` (#1109: NavBar running-count badge removed; signal now lives only in the tab; #3451: shown in the "N shown" row)
- [x] Live status dot is green when WebSocket connected — `isConnected` from `useWebSocket()`

### 2. Non-admin access control
**Action**:
- Log in as a non-admin user who owns/is shared on a subset of agents
- Navigate to `/operations?tab=executions`

**Expected**: Only executions for accessible agents are shown

**Verify**:
- [x] Rows for agents the user cannot access do not appear — covered by unit test `test_non_admin_filtered_to_accessible`
- [x] `GET /api/executions` returns 200 (not 403) with filtered results — `accessible_agent_names` returns `[]` (empty), not raise
- [x] User with zero accessible agents sees empty state, not 500 — covered by `test_empty_agent_names_returns_empty` + `test_empty_agent_names_no_division_by_zero`

### 3. Filters update list and stat cards
**Action**:
- Apply status filter (e.g. `failed`), then trigger filter (`schedule`), then time range (`Last 1h`)

**Expected**: Each filter narrows both the row list and the stat card totals

**Verify**:
- [x] Stat card "Total" reflects filtered window — `refresh()` runs `fetchStats()` + `fetchExecutions()` in parallel on every `setFilter()`
- [x] "Success rate" recalculates per filter — computed in Python from filtered `success_count / total`
- [x] "X shown" count below filter bar matches visible rows — bound to `store.rows.length`
- [x] "Clear filters" resets to default 24h view — `clearFilters()` resets `filters` to defaults

### 4. Running strip and live updates
**Action**:
- Trigger a schedule manually while the Executions tab (`/operations?tab=executions`) is open

**Expected**: "N running now" appears in the "N shown" row without moving the list; row for the running execution appears at top

**Verify**:
- [ ] The count disappears when execution completes (WS event fires refresh) — requires live schedule run to fully verify end-to-end; WS handler logic confirmed via code review
- [x] No manual refresh required — `handleWebSocketEvent` calls `refresh()` on a run's `chat_start` activity, at its start and at its end (#4813)

### 5. Load more pagination
**Action**:
- Ensure >50 executions exist; navigate to `/operations?tab=executions` with no filters

**Expected**: "Load more" button appears; clicking appends next 50 rows

**Verify**:
- [x] First 50 rows loaded on mount — verified 2026-05-15 with 83 seeded rows in 24h window
- [x] "Load more" appends without duplicating existing rows — `loadMore()` calls `fetchExecutions({ append: true })` with `offset = rows.length`
- [x] Button disappears when all rows are loaded — every read asks one row past its window; no extra row → `hasMore` false, also for a list of exactly 50 (#3451)
- [x] Loaded rows survive the 30 s poll and the WS refresh, and the reader's row stays put (#3451 — `src/frontend/tests/unit/executionsStoreWindow3451.spec.js`, `src/frontend/e2e/operations-bounded-lists.spec.js`)

### 6. Search
**Action**:
- Type a substring of a known task message into the search box

**Expected**: After 300ms debounce, only matching executions are shown

**Verify**:
- [x] Partial match works (message contains substring) — backend SQL `message LIKE ?` with `%search%`; covered by `test_search_filter`
- [x] Clearing search restores full list — `setFilter('search', '')` falls back to no `search` condition in SQL

### 7. `running_count` is always live (independent of hours filter)
**Action**:
- Set time range to "Last 1h"; ensure a running execution started >1h ago exists

**Expected**: `running_count` still reflects it; "Total" does not

**Verify**:
- [x] `GET /api/executions/stats?hours=1` returns `running_count > 0` for old running row — covered by `test_running_count_is_not_windowed`
- [x] `total` in same response does NOT count that old row — same test asserts `total` excludes the >1h row

**Edge Cases**:
- [x] `?hours=0` (all-time): stat card totals include rows older than 30 days — covered by `test_all_time_includes_old_row`
- [x] Invalid `?status=__bad__` silently ignored — router validates against `_VALID_STATUSES`, falls through to no filter
- [x] Invalid `?hours=99` falls back to 24h window — router validates against `_VALID_HOURS = {0, 1, 6, 24, 168, 720}`
- [x] `?limit=200` (max) returns up to 200 rows without error — `limit` clamped 1–200 in router
- [x] A filter change during a poll or Load more wins: the older read lands and is dropped (`_listGen`, #3451); a poll, WS trigger or Stop refresh during a read runs once after it (`_refreshQueued`)

**Cleanup**:
- [x] No cleanup needed — read-only dashboard

**Last Tested**: 2026-05-15 (dev review with 83+ seeded executions)
**Tested By**: Alex Korin (manual UI review + unit tests `tests/unit/test_fleet_executions.py` — 28 passing)
**Status**: Verified
**Issues**: Test 4 strip-disappears-on-WS-completion requires a real schedule run to validate end-to-end; logic confirmed via code review.
