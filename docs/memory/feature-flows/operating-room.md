# Operations (OPS-001)

> **Status**: Implemented (Phases 1-4)
> **Updated 2026-11-26 (trinity-enterprise#1367)**: an alert an agent raises again keeps its age. When an agent's `alert` replaces its own pending `alert`, the successor carries `first_raised_at` and `raise_count`; the oldest-first orders and the aging bound read the first raise, the card says "raised N times · first raised 3d ago", and a repeat that reaches the same people in the same room at no higher priority sends no `operator_queue_new` and posts no room line. See "An alert raised again" under Replacing a pending ask.
> **Updated 2026-10-23 (#3451)**: the four list tabs (Needs Response, Notifications, Executions, Resolved) never grow the page. The list takes the height the header, tabs and panel chrome leave and scrolls inside a `BoundedRegion` (design-system p28); with a 20rem floor, a window too short for chrome + 20rem scrolls the page by the shortfall only. Stated totals, filters and stats stay in view; Load more sits at the end of the scroll. Nothing that toggles on its own stacks above the list any more (p30): the Notifications bulk actions moved into the list header, "N running now" into the Executions count row, and the Needs Response stale banner holds until a read succeeds. A filter change returns the list to its first row; a poll never does. See "UX Behaviors" item 14.
> **Updated 2026-10-19 (#3302)**: no operator-queue count or list is a capped window any more. `utils/operatorQueueRead.js` reads EVERY pending ask (one 500-row offset page, then a keyset walk past it) and the newest ended asks after the pending section; Operations states the Resolved window ("340 resolved · latest 200 shown") and a partial pending read ("703 pending responses (500 shown)") in its subtitle; off the Operations page a queue event reads only the two counts (`limit=1` → `total`), and the NavBar reads them on mount; Clear All over 500 asks runs in agent-packed batches. See "Reading the queue without a window" below.
> **Updated 2026-10-14 (trinity-enterprise#901)**: an agent WITHDRAWS one of its own pending asks that became moot — `withdraw_ask(request_id, reason)` → `POST /api/agents/{name}/operator-queue/{request_id}/withdraw` ends it `cancelled` / `disposed_by='agent'` with the reason and no successor. See "Withdrawing a pending ask" below.

> **Updated 2026-10-05 (#3247)**: an agent REPLACES one of its own pending asks instead of re-asking — `ask_operator(replaces=<request_id>)` ends the predecessor (`disposed_by='agent'`, reason `replaced`) and creates the successor atomically; every composed turn lists the agent's pending asks. See "Replacing a pending ask" below.
> **Updated 2026-09-29 (trinity-enterprise#715)**: machine keys read the queue without a person's identity — an allowlist projection on the get/list routes, the platform's heads-ups about a person hidden from them, no `responded_by` in the file write-back, no email on the clear-resolved trigger. See "Person fields withheld from machines" below.
> **Updated 2026-09-25 (trinity-enterprise#611, PR B)**: agents RAISE asks natively — `POST /api/agents/{name}/operator-queue` and MCP `ask_operator` (self-acting) into `ask_service.raise_ask`: named 422s, replay of the first receipt, a 15-minute deadline floor, a re-ask linked to the agent's own expired ask (`supersedes_expired`, 422 `reask_requires_link` without it), role addressing, an atomic per-agent depth cap. The row is outside the file contract; the poller skips a file entry re-using a native id, counts only what it inserted, and logs the file channel's deprecation. The prompt leads with `ask_operator`. See [Raising an ask](#raising-an-ask-trinity-enterprise611-pr-b).
> **Updated 2026-09-25 (trinity-enterprise#611, PR A)**: how an ask ENDS (OPS-001-ENDINGS). Every ending — the operator answer, the Workspace answer, single cancel, bulk cancel, expiry — goes through one sink, `services/ask_service.py` (compare-and-set → one audit row per transition → one thin WS trigger → ending observers). An endings ledger on the row (`disposition` answered|cancelled|expired, `disposed_at`, `disposed_by` person|timeout, `disposed_by_email`, `disposition_reason`, `batch_id`; migration `operator_queue_ask_object` / Alembic `0076`, which also adds the six agent-raised-ask columns PR B writes). Only a person ends an ask (403 `person_required` for agent/system/other keys). An answer after `expires_at` is 409 `expired`. The ent#329 wake fires on ANY ending (new trigger `operator_ending` for cancel/expiry). An agent reads its own ask back by `request_id` (`GET /api/agents/{name}/operator-queue/{request_id}`, MCP `get_my_ask`), and every composed turn lists the endings of the last 24 h. Surfaces show who and when. See "Endings" below.
> **Updated 2026-09-23 (#2915)**: the file sync tells the truth (OPS-001-HONEST). Eight nullable columns record what the poller last established about the agent's file entry (`sync_state` / `sync_detail` / `sync_updated_at` / `last_confirmed_at`), whether an answer reached it (`delivery_state` / `delivery_detail` / `delivery_updated_at`) and whether the human answered a diverged item knowingly (`divergence_acknowledged_at`); the write-back delivers only into a matching, still-pending entry, re-reads before writing and writes with `if_match` (the agent server's `PUT /api/files` is atomic and answers 412); `POST …/respond` and the portal answer return **409 `item_diverged`** unless `acknowledge_divergence` is set; every list/get carries server-computed `aging` / `aged_since` and the list carries `undelivered_count` / `closed_by_filer_count`; one `operator_queue_sync` WS trigger per cycle; audit rows for the accountability transitions only. See "Sync honesty" below.
> **Updated 2026-06-11 (#1017)**: "Clear All" -- per-tab bulk clear on the operator tabs. Two new endpoints (`POST /api/operator-queue/bulk-cancel`, `POST /api/operator-queue/clear-resolved`), a new `cleared_at` hide column (clear-resolved hides, never deletes), a new WS event (`operator_queue_cleared`), a respond-race 409, and terminal-status (cancelled/expired) write-back to agent queue files.
> **Updated 2026-06-09 (#1109)**: Frontend IA refactor -- "Operating Room" renamed to **Operations** and extended from 3 to **5 tabs** (added Health + Executions). View `OperatingRoom.vue` -> `Operations.vue`, route `/operating-room` -> `/operations`. NavBar "Health"/"Ops"/"Executions" links collapsed into one "Operations" link. Legacy routes redirect.
> **Requirements**: [OPERATOR_QUEUE_OPERATING_ROOM.md](../../requirements/OPERATOR_QUEUE_OPERATING_ROOM.md)
> **Tests**: `tests/test_operator_queue.py`, `tests/test_ops_clear_all.py` (#1017)

---

## Overview

Operations is the unified command center for fleet operator-facing surfaces: agent-to-operator communication (the operator queue + notifications) plus fleet Health monitoring and the fleet Executions list. Agents communicate through a standardized file-based protocol (`~/.trinity/operator-queue.json`), which the platform syncs to a database and presents as actionable cards. The page is a single **5-tab** interface (`Operations.vue`).

The five tabs cover:
- **Needs Response** -- Operator queue items requiring action (approvals, questions, alerts)
- **Notifications** -- Agent notifications with filtering, bulk actions, and acknowledgement (formerly the standalone Events page)
- **Health** (admin-only) -- Fleet monitoring, rendered by `MonitoringPanel.vue` (extracted from the deleted `views/Monitoring.vue`). Tab is admin-gated; see below.
- **Executions** -- Fleet execution list, rendered by `ExecutionsPanel.vue` (extracted from the deleted `views/Executions.vue`). Per-execution detail route `/agents/:name/executions/:executionId` (`ExecutionDetail.vue`) is unchanged.
- **Resolved** -- Completed operator queue items

`VALID_TABS = ['needs-response', 'notifications', 'health', 'executions', 'resolved']`.

Three operator queue request types:
- **Approval** -- Agent needs a yes/no or multi-choice decision
- **Question** -- Agent needs freeform guidance
- **Alert** -- Agent is reporting a situation (acknowledgement only)

### An admin's key raising an ask for an agent (trinity-enterprise#1024)

`ask_operator`, `get_my_ask` and `withdraw_ask` take an optional `agent_name`. With an admin's user-scoped key, the MCP sends `X-Trinity-Act-As-Agent`, `get_current_user` admits it (`dependencies.admit_act_as`), and `get_self_acting_agent` holds the request to that agent's path. The ask renders like the agent's own; its `raised`, `withdrawn` and `replaced` audit rows carry `acted_by: user:<id>`. `ask_for_credential` is not part of this. Rule and refusals: `requirements/auth.md`.

## User Story

As an operator, I want a single inbox where I can see and respond to all agent requests and notifications so that I can manage my fleet efficiently without switching between pages.

---

## Entry Points

- **UI**: `src/frontend/src/views/Operations.vue` -- `/operations` route (5 tabs via `?tab=` query param). Renders operator-queue tabs plus `MonitoringPanel.vue` (Health) and `ExecutionsPanel.vue` (Executions).
- **API**: `GET /api/operator-queue` -- List queue items
- **API**: `POST /api/operator-queue/{id}/respond` -- Submit response
- **API**: `GET /api/operator-queue/stats` -- Queue statistics
- **API** (#1017): `POST /api/operator-queue/bulk-cancel` / `POST /api/operator-queue/clear-resolved` -- per-tab "Clear All" bulk actions
- **API**: `GET /api/notifications` -- List agent notifications (used by Notifications tab)
- **API**: `GET /api/monitoring/status` -- Fleet health (Health tab, admin-only)
- **API**: `GET /api/executions` / `GET /api/executions/stats` -- Fleet execution list + stats (Executions tab)
- **MCP** (#1101): `list_operator_queue` (broad or scoped by `agent_name`) and `get_operator_queue_item` -- read-only triage surface over the queue for agents and external Claude Code clients (`src/mcp-server/src/tools/operator_queue.ts`). Agent-scoped keys are gated in the MCP layer to `{self} ∪ permitted` — the MCP gate is the authorization point. The REST list also narrows an agent key to `{self} ∪ agent_permissions` before its limit, for completeness, and the tool passes its own permit set as `agent_names`, so the MCP post-filter is now a belt (trinity-enterprise#815; enforcement on the raw routes is ent#629). `respond_to_operator_queue` (#1104) proxies the respond route — since trinity-enterprise#611 only with a person's user-scoped key (the backend refuses agent- and system-scoped keys, 403 `person_required`).
- **MCP / API** (trinity-enterprise#611): `get_my_ask` → `GET /api/agents/{name}/operator-queue/{request_id}` -- an agent reads back ITS OWN ask by the `request_id` it chose (self-acting: the agent comes from the key); a redacted projection that survives Clear All.
- **MCP / API** (trinity-enterprise#611, PR B): `ask_operator` → `POST /api/agents/{name}/operator-queue` -- an agent raises an ask AS ITSELF and gets a receipt; the native replacement for the queue file.
- **NavBar**: Single "Operations" link (`to="/operations"`, active when `$route.path === '/operations'`) with one combined badge `combinedOpsCount = operatorQueueStore.pendingCount + notificationsStore.pendingCount`. Replaces the former separate Health (`/monitoring`), Ops (`/operating-room`), and Executions (`/executions`) links + their badges.
- **Legacy redirects** (all preserve bookmarks): `/operating-room` (FUNCTION form, preserves `?tab=` query) -> `/operations`; `/monitoring` -> `/operations?tab=health`; `/executions` -> `/operations?tab=executions`; `/events` -> `/operations?tab=notifications`
- **Agent**: raises asks with `ask_operator`; the queue file `~/.trinity/operator-queue.json` inside the container is the fallback for two releases
- **Workspace Inbox** (trinity-enterprise#610): the addressee's door onto the SAME rows — its Action tab is the Workspace asks list (`addressed_to_email = me`, pending), answered through the same ask sink. Four windows (Operations, `/m`, the Workspace ask surfaces, the Inbox) on one ask table; no copy is kept.

---

## Frontend Layer

### Components

| File | Lines | Purpose |
|------|-------|---------|
| `src/frontend/src/views/Operations.vue` | -- | Main page -- 5-tab layout (Needs Response / Notifications / Health / Executions / Resolved), `?tab=` deep linking, combined subtitle, refresh button, polling lifecycle. Container is `max-w-7xl`; narrow operator card-feed tabs re-constrain to `max-w-3xl mx-auto`; Health/Executions panels own their `max-w-7xl` width. Tabs toggle by `v-if` (not v-show) so each panel's store-owned polling tears down on tab-leave. **Bounded list tabs (#3451)**: on `BOUNDED_TABS` (`isBoundedTab`) the root is `min-h-dvh flex flex-col` and every link down to the list is `grow basis-0` (never `flex-1`, whose 0% basis regrows the page); Health and Reports keep the plain `min-h-screen` page. The Needs Response stale banner reads `staleQueueError`, held from a failed read until one succeeds (`loadList` clears `error` as each read starts). Operator-queue polling (`operatorQueueStore.startPolling(10000)`) and `agentsStore.fetchAgents()` run once at container level (queue polling drives Needs Response/Resolved feeds AND the NavBar badge). `isAdmin = computed(() => authStore.role === 'admin')` gates the Health tab. **Clear All** (#1017): per-tab button (operator tabs only via `isOperatorTab`, hidden when `clearableCount === 0`, `data-testid="ops-clear-all"`, lines 94-106) opens a `ConfirmDialog` (variant danger) with tab-specific blast-radius copy (`clearConfirmTitle`/`clearConfirmMessage`, lines 283-298); `confirmClearAll()` (lines 300-318) routes: needs-response -> `operatorQueueStore.bulkCancel(openItems ids)`, notifications -> `notificationsStore.dismissAll()`, resolved -> `operatorQueueStore.clearResolved()`. |
| `src/frontend/src/components/MonitoringPanel.vue` | -- | Health tab -- fleet monitoring content extracted from the deleted `views/Monitoring.vue`. Rendered `v-if="activeTab === 'health' && isAdmin"`. |
| `src/frontend/src/components/ExecutionsPanel.vue` | -- | Executions tab -- fleet execution list extracted from the deleted `views/Executions.vue`. The "N running now" count (the running-count badge that used to live on the NavBar Executions link) sits in the "N shown" row since #3451, so a run starting no longer pushes the list down. The list card is the tab's `BoundedRegion`; a filter change scrolls it to the top. |
| `src/frontend/src/components/BoundedRegion.vue` | -- | (#3451) The bounded viewport primitive (design-system p28): a named, focusable `role="region"` that scrolls on one axis. `fill` (default) takes the rest of a flex column from a 0px basis with a 20rem floor; `scrollToTop()` for a new query. Wraps each Operations list tab's state chain, so a poll keeps the node and the reader's place. |
| `src/frontend/src/components/operator/QueueCard.vue` | 1-253 | Expandable card -- `AgentAvatar` component (with real avatar images from agents store), markdown body, inline response controls |
| `src/frontend/src/components/operator/AskMarkdown.vue` | — | The one renderer for an ask's agent-written text (#3115): the question as sanitised block markdown (`renderMarkdown`), and the title, option labels and given answer inline-only (`renderInlineMarkdown`). Shared by `QueueCard`, `ResolvedCard`, the Workspace `PortalAsks` and `/m`, so an ask reads the same on every surface |
| `src/frontend/src/components/operator/ResolvedCard.vue` | 1-82 | Compact resolved item -- `AgentAvatar` component (with real avatar images), checkmark + response text for responded/acknowledged items; for response-less terminal items (cancelled/expired, #1017) renders a gray X badge "Cancelled"/"Expired" instead (`isTerminalWithoutResponse`, lines 17-40, 59-61) |
| `src/frontend/src/components/operator/NotificationsPanel.vue` | 1-541 | Notification list with agent/type/priority/status filters, bulk actions (acknowledge/dismiss — in the list card's fixed-height header row since #3451, never a bar above the list), stats row, expandable messages, empty state. The rows, their states and Load more scroll in the tab's `BoundedRegion`; `applyFilters`/`clearFilters` scroll it to the top. |
| `src/frontend/src/components/operator/QueueItemDetail.vue` | 1-286 | Detail panel -- full item view with response controls (approval/question/alert) |
| `src/frontend/src/components/NavBar.vue` | -- | Single "Operations" nav link with combined badge count (queue + notifications); imports operatorQueue and notifications stores only |

### Route

```
/operations                          -> Operations.vue (route name 'Operations', meta: { requiresAuth: true })
/operations?tab=needs-response       -> Needs Response tab (default)
/operations?tab=notifications        -> Notifications tab
/operations?tab=health               -> Health tab (admin-only; non-admins coerced to default)
/operations?tab=executions           -> Executions tab
/operations?tab=resolved             -> Resolved tab
/operating-room                      -> REDIRECT to /operations (FUNCTION form, preserves ?tab= query)
/monitoring                          -> REDIRECT to /operations?tab=health
/executions                          -> REDIRECT to /operations?tab=executions
/events                              -> REDIRECT to /operations?tab=notifications
```

Registered in `src/frontend/src/router/index.js`:
```javascript
{
  path: '/operations',
  name: 'Operations',
  component: () => import('../views/Operations.vue'),
  meta: { requiresAuth: true }   // NOT requiresAdmin -- Health is gated at the tab level
}
```

Legacy redirects (`src/frontend/src/router/index.js`), all preserving bookmarks:
```javascript
{ path: '/monitoring', redirect: { path: '/operations', query: { tab: 'health' } } },
{ path: '/executions', redirect: { path: '/operations', query: { tab: 'executions' } } },
{ path: '/events', redirect: '/operations?tab=notifications' },
// FUNCTION form so existing ?tab= deep links survive the rename
{ path: '/operating-room', redirect: to => ({ path: '/operations', query: to.query }) },
```

**Admin gating of the Health tab**: the `/operations` route is `requiresAuth` only -- non-admins still reach Ops/Executions. Health is gated at the tab level: the tab button is `v-if="isAdmin"`, the panel render is `v-if="activeTab === 'health' && isAdmin"`. A non-admin landing on `?tab=health` (e.g. via the `/monitoring` redirect) is coerced to the default `needs-response` tab by `resolveTab()`. A `watch(isAdmin)` bounces off health if the role resolves async to non-admin, and re-selects health for an admin deep-link once the role confirms.

Tab selection uses `?tab=` query parameter. `Operations.vue` reads `route.query.tab` on mount and validates against `VALID_TABS = ['needs-response', 'notifications', 'health', 'executions', 'resolved']`. Defaults to `'needs-response'` if invalid, missing, or `health` for a non-admin. Tab switches call `switchTab()` -> `router.replace()` to update the URL without navigation.

### State Management

**Primary Store**: `src/frontend/src/stores/operatorQueue.js` (239 lines) -- Manages the operator queue (Needs Response + Resolved tabs)

**Additional Stores** (used by Notifications tab; see its own flow doc for full details):
- `src/frontend/src/stores/notifications.js` (315 lines) -- Manages notification list, filters, bulk actions, pending count. Used by `NotificationsPanel.vue`. Key getters: `pendingCount`, `hasUrgentPending`.
- `src/frontend/src/stores/agents.js` -- Provides agent data including `avatar_url`. Fetched on mount by `Operations.vue` (once, at container level) if not already loaded. Used by `QueueCard.vue` and `ResolvedCard.vue` to resolve agent avatar images.

**Operator Queue Store State:**
- `items` (ref) -- Array of queue items from backend API
- `expandedItemId` (ref) -- Currently expanded card (null = none)
- `autoExpandArmed` (ref, #1927) -- the landing rule's arming bit: `true` at store creation, consumed by an auto-expand, cleared by ANY human `toggleExpand`, re-armed (store-internal `watch`) whenever `openItems` drains to zero
- `activeTab` (ref) -- Tab state (note: the 5-tab switching is managed locally in Operations.vue, not in the store)
- `loading` (ref) -- Loading state
- `error` (ref) -- Error message

**Getters (computed):**
- `openItems` -- Pending items sorted by priority order (critical=0, high=1, medium=2, low=3), then by created_at ascending
- `resolvedItems` -- Items with status in `RESOLVED_STATUSES = ['responded', 'acknowledged', 'cancelled', 'expired']` (cancelled/expired added by #1017 -- previously cancelled items vanished from the UI entirely), sorted by `responded_at || created_at` descending (lines 53-61)
- `pendingCount` -- The pending count every header shows (NavBar badge, subtitle, tab badge). Since #3302 it reads the `pendingTotal` ref, written by the list read (the complete pending set), by `fetchCounts` off the Operations page (`total`), and by an answer (optimistic decrement) — never derived from a window
- `criticalCount` -- Pending critical asks, same writers (`criticalTotal`); a partial list read takes it from a `priority=critical&limit=1` read (drives badge color: red+pulse vs orange)
- `pendingComplete` / `pendingCountExact` / `resolvedTotal` (#3302) -- whether the pending read finished, whether its count was verified, and how many asks ended in all (null = unknown) — the subtitle's stated totals
- `openItemsByAgent` -- Open items grouped by agent_name
- `getProfile(agentName)` -- Returns `{initials, color, role}` using deterministic hash of agent name against 8 Tailwind colors (legacy; `QueueCard` and `ResolvedCard` now use `AgentAvatar` component with real avatar images instead)

**Actions:**
- `fetchItems()` -- the list read, `utils/operatorQueueRead.js::readQueueSnapshot` (#3302): today's `?limit=200` page first (one request for a normal queue), then a top-up of the ended window or a pending walk + an ended read past it only when that page cannot hold them. Single-flight with ONE trailing rerun (a burst of WS triggers costs one more read; every caller settles when the chain drains, so a notice written after `await fetchItems()` outlives the reads queued behind it), and a write generation bumped by an acknowledged answer / bulk cancel / clear makes a read that left before it read again (up to twice) rather than paint the old state
- `fetchCounts()` (#3302) -- the two counts alone (`status=pending&limit=1`, `+priority=critical`, read `total`); single-flight; failures keep the last value
- `refresh()` (#3302) -- `fetchItems()` while a view renders the list (`startPolling` marks it live), `fetchCounts()` everywhere else; every WS trigger calls it
- `respondToItem(id, response, responseText)` -- `POST /api/operator-queue/{id}/respond` with a body built by `utils/operatorQueue.js::queueResponseBody` (#2370 — the decision rides `response`, the note rides `response_text`, trimmed, empty → `null`; the ONE builder shared with `/m`), optimistic local update mirroring that body, auto-advance to next open item. On **409** (item left 'pending' under us, e.g. another operator's bulk-cancel landed first, #1017) **or 400** (already terminal) — `respondRefusedAsNotPending` — sets `error` to the shared attribution-free `QUEUE_RESPONSE_NOT_RECORDED` copy and refetches (`stores/operatorQueue.js` ~line 116-158; 404 "row gone" is treated the same). The refetch is **awaited and the copy assigned after it**: `fetchItems()` nulls `error` in its own synchronous prologue, so assigning first and calling it un-awaited destroyed the notice in the same tick. That was survivable while 409 was the only refused status, but `respondRefusedAsNotPending` also takes 400 and 404 — which previously fell through to the generic `apiErrorMessage` branch and *did* report — so the ordering had to be fixed with the widening or two statuses would have gone silent. A failed refetch's own message is deliberately overwritten by the not-recorded copy. Remaining under **#2377**: `Operations.vue` still renders `error` only as the `:detail` of the "Couldn't refresh the queue" banner, and `InlineError` puts `detail` inside a **collapsed `<details>` disclosure** — so the operator sees a headline about *refreshing* and must expand "Technical detail" to learn their answer was not recorded; the next 15s poll then clears it. Verified against the running stack: with the fix, the banner renders and the copy is one click away; without it, no banner renders at all. This is the fetch-error field carrying a verb outcome and it needs its own field/surface (#2377's own AC — of which "the store test asserts the notice is observable after a 409 and a 400" is now satisfied here)
- `bulkCancel(ids)` -- `POST /api/operator-queue/bulk-cancel` via shared `api.js` client, in batches of ≤ 500 ids packed by agent (`utils/operatorQueue.js::bulkCancelBatches`, #3302 — each agent's asks end in one batch, so "one turn per agent" holds); refetches; returns `{cancelled, skipped, batch_ids}`. A batch failing after one landed refetches first, then sets `error` (#1017)
- `clearResolved(agentName = null)` -- `POST /api/operator-queue/clear-resolved` via `api.js`; refetches; returns `{cleared}` (#1017, line 154-166)
- `acknowledgeItem(id)` -- Shorthand that calls `respondToItem(id, 'acknowledged', '')` (line 168-170)
- `toggleExpand(id)` -- Toggle expandedItemId AND disarm auto-expand (a human took control — #1927)
- `maybeAutoExpand()` (#1927) -- expand the first open item iff armed and no OPEN item is already expanded (`utils/loadingState.js::decideAutoExpand` checks membership of `expandedItemId` in the open set, so an id answered while the operator was away never blocks the rule); consumes the armed bit. Called by `Operations.vue`'s `watch(() => store.openItems, …, { immediate: true })`
- `handleWebSocketEvent(data)` -- Handles real-time updates from WebSocket; every refetching trigger (`_new`, `_responded`, `_cancelled`, `_cleared`, `_sync`) calls `refresh()` (#3302)
- `startPolling(interval)` -- Begin polling with initial fetch + setInterval (default 15s, called with 10s from Operations.vue at container level); marks the list live
- `stopPolling()` -- Clear poll timer; the list is no longer live

### API Calls

```javascript
// List items (fetchItems, #3302) — the reader decides how many requests
const snap = await readQueueSnapshot(
  (params) => http.get('/api/operator-queue', { params, headers: authStore.authHeader }),  // utils/boundedHttp.js (30 s)
  { pageLimit: 200, endedLimit: 200 })   // page 1 = GET ?limit=200, as before

// Counts only (fetchCounts, #3302) — off the Operations page
await http.get('/api/operator-queue', { params: { status: 'pending', limit: 1 } })                       // .total
await http.get('/api/operator-queue', { params: { status: 'pending', priority: 'critical', limit: 1 } }) // .total

// Respond to item (respondToItem) — body from utils/operatorQueue.js (#2370)
const body = queueResponseBody(response, responseText)  // { response, response_text: trimmed || null }
await axios.post(`/api/operator-queue/${id}/respond`, body, { headers: authStore.authHeader })

// Clear All on Needs Response tab (bulkCancel, #1017) — via shared api.js client
await api.post('/api/operator-queue/bulk-cancel', { ids: batch })   // per agent-packed batch -> {cancelled, skipped, batch_id}

// Clear All on Resolved tab (clearResolved, #1017)
await api.post('/api/operator-queue/clear-resolved', { agent_name: agentName })  // -> {cleared}
```

### WebSocket Events

Handled in `src/frontend/src/utils/websocket.js:147-149`:

Events are keyed by `type` (not `event`), dispatched from the `default` case in the WebSocket message handler:

```javascript
if (data.type === 'operator_queue_new' ||
    data.type === 'operator_queue_responded' ||
    data.type === 'operator_queue_cancelled' ||   // trinity-enterprise#611
    data.type === 'operator_queue_acknowledged' ||
    data.type === 'operator_queue_cleared' ||
    data.type === 'operator_queue_sync') {   // #2915
  operatorQueueStore.handleWebSocketEvent(data)
}
```

Event handling in the store (`handleWebSocketEvent`, line 177-200):
- `operator_queue_new` -- Triggers full `fetchItems()` refetch to get complete item data
- `operator_queue_responded` / `operator_queue_cancelled` (trinity-enterprise#611) -- an ask ended; the trigger is thin (`{id, agent_name}` only, #918) and agent-keyed so the ent#467 `/ws` filter scopes it -- triggers full `fetchItems()` refetch (the old responded payload carried the responder's email and the answer, patched locally)
- `operator_queue_acknowledged` -- Updates item status to 'acknowledged' locally
- `operator_queue_cleared` (#1017) -- Bulk clear by an operator (any browser tab/user) -- triggers full `fetchItems()` refetch of authoritative state
- `operator_queue_sync` (#2915) -- the poller changed some row's sync/delivery state this cycle; ONE thin trigger per cycle (no payload, #918) -- triggers full `fetchItems()` refetch

### Response Controls by Type

| Type | UI Control (QueueCard.vue) | Submit Action |
|------|---------------------------|---------------|
| Approval | Option buttons (green/red/blue border) from `offeredChips(item)` + a neutral **Something else** chip (#3242; hidden when `decided_by_options`) + text input + Send | `respondToItem(id, selectedOption, note)` — or `respondToItem(id, '(something else)', instruction)` |
| Question | Textarea + "Send Answer" button (line 136-156) | `respondToItem(id, answerText, '')` |
| Alert | "Got it" button (line 159-166) | `acknowledgeItem(id)` |

The type pill text comes from `utils/operatorQueue.js::queueTypeLabel` (`Needs approval` / `Question` / `Heads up`), shared with `/m` (#2370). **The `/m` mobile admin mirrors this table** — approval: select → restated consequence → optional note → `Cancel` + `Send: <option>` (nothing sends on one tap), or the **Something else** chip → instruction (required) → `Send instruction` (#3242); question: text + Send; alert: `Got it` — and builds the identical body via `buildQueueResponse` (see [mobile-admin-pwa.md](mobile-admin-pwa.md)). The Workspace asks panel posts to its own endpoint/model and is **not** yet a consumer of the shared builder (#2375).

**An approval's decision must be one it OFFERED (#2376).** `OperatorResponse.response`
is a bare `str` and every layer passed it through verbatim — router, DB write,
and the write-back into the agent's own queue file — so no layer checked
membership. #2370 recorded `response: "approved"` against
`options: ["Approve", "Deny"]` for five months without a single 4xx, and the
agent read back a decision string it never offered.
`services/operator_queue_choices.py` is the one rule: for `type == "approval"`
with a usable options list, a non-empty `response` outside it is a named **422**
`response_not_an_offered_option` **carrying the offered list** — a refusal that
does not name agent-authored strings leaves the operator guessing. Matching is
**exact**: only the agent knows whether `approve` and `Approve` mean the same
thing to it, so normalising here would answer that on its behalf. Exempt, all
spelled as the same absence rather than as special cases at the call site:
questions, alerts, approvals that offered nothing, a non-list or non-string
blob, and one whose options were replaced by the #1632 size-cap marker (that
placeholder RECORDS that the choices were dropped, so it is neither binding nor
selectable). A text-only answer is untouched — an empty `response` means the
field was never filled in, not that it is wrong. The rule sits at the SINK
rather than in a router because this is the approval channel for irreversible
actions (#1402, ent#329) with four producers today; both writers
(`routers/operator_queue.py`, `client_portal/asks/service.py`) call it, and an
AST caller-parity guard (`tests/unit/test_2376_approval_response_membership.py`,
the #1677 shape) fails CI if a third writer appears without it.

**One sanctioned off-menu answer: `(something else)` (#3242).** A closed menu
left a person no way to say "none of these — do this instead". The sink now
accepts exactly ONE value besides an approval's own options: the
platform-reserved literal `SOMETHING_ELSE = "(something else)"`, defined once
beside `OPTIONS_DROPPED_MARKER` in `operator_queue_choices.py` and mirrored
verbatim in `utils/operatorQueue.js` and `src/mcp-server/src/types.ts` (a
parity test reads all three). It means *none of the offered options is
approved — carry out none of them*; the person's instruction travels in
`response_text`, never as `response` (the #2375 class), and no column was added.
`validate_response_choice(item, response, *, response_text)` — `response_text`
keyword-only and required, so a stale two-argument call fails loudly — handles
the literal **before** membership: on a non-approval it is **422
`reserved_value`**; with a blank/whitespace instruction it is **422
`instruction_required`**; otherwise it is accepted regardless of the offered
list. It is never filtered out of `usable_options`, so an approval whose only
option is the literal stays closed to every other string, and an agent that
offered the literal itself gets the reserved meaning, not a second one. Every
other unoffered string is still `response_not_an_offered_option`. Two more
doors: `ask_service.answer` refuses the literal on a platform-minted approval
(a skill gate counts only `Approve`, and no agent reads the text) with **422
`not_off_menu`** via `decided_by_options(item)`; and `ask_operator`'s raise
path refuses an option equal to the literal (**422 `invalid_options`**). Both
writers map the three `ReservedAnswerError` subclasses to named 422s
(`{code, message}`), and `OperatorResponse.response_text` is bounded at 4000
like the Workspace answer and the resume frame. The ent#329 resume frame says
what the literal means in one platform sentence **above** the data fence; inside
it the answer is `answer: (something else)` and the instruction stays under
`notes:`. The contract text (platform prompt `approval` bullet and the queue-file
write-back paragraph, `prompt.md`, the agent guide, the `ask_operator` /
`get_my_ask` / `respond_to_operator_queue` descriptions) names the literal; a
`test_1402_prompt_contract.py` sentinel pins it.

Surfaces: every producer shows a **Something else** chip after the agent's
chips (`offeredChips(item)` = `optionsOf` minus the literal and the size-cap
marker, which also stopped the marker rendering as a pickable chip), neutral
styled, never the index-coloured arms. On `QueueCard` / `QueueItemDetail` and
the Workspace typing with no pick **auto-arms** the chip; the field label,
placeholder and Send copy flip ("Send instruction", "Instruction (required)"),
and Enter never sends an auto-armed state. `/m` gates its form on a pick, so
there the chip is tapped first. Send needs the instruction everywhere
(`buildQueueResponse` returns `null` for the literal with a blank note), inputs
cap at 4000, and `respondToItem` now returns success so `QueueItemDetail`
clears the form only when the send landed (a 409 divergence no longer wipes the
typed text). **The chip is hidden on platform-minted approvals on every surface** —
`decidedByOptions(item)` reads the boolean `decided_by_options` that both the
Workspace ask projection and the operator-queue list/item projections carry
(`ask_service.decided_by_options`, the sink's own predicate over every reserved
id prefix; it says nothing else about the item, and the machine view omits it).
The `gate-` id prefix is only the SPA's fallback for an item without the field.
MCP `list_operator_queue` / `get_operator_queue_item` pass it through unchanged.
So no surface offers an answer the sink would refuse; `not_off_menu` is the belt. A human
never reads the token: resolved views (`ResolvedCard`, the Detail resolved
view) render `decisionLabel(response)` → "Something else", and the Workspace
"your recent answers" line is `Something else: <instruction excerpt>`.
Tests: `tests/unit/test_3242_something_else.py`, the extended #2376 AST guard,
the five `*SomethingElse*` vitest specs, `src/mcp-server/src/operator_queue.test.ts`.

### Reading the queue without a window (#3302)

Every operator surface used to derive its counts and lists from ONE capped page of `GET /api/operator-queue`; past the cap the numbers stopped being true and nothing said so, and — the route lists pending rows first — 200 pending asks pushed every ended ask out of the desktop window. `src/frontend/src/utils/operatorQueueRead.js` is now the one read path; each caller passes its own client as `get(params)`.

- **`readPendingQueue(get, {params})`** → `{items, total, complete}`: page 1 is an offset-mode `status=pending&limit=500` read (no walk → no Redis snapshot write); past it the read restarts as a keyset walk (`cursor=start` → `next_cursor`) whose rows REPLACE page 1, capped at 20 pages. A walk failure (503 no Redis, 410 expired, …) returns page 1; the cap or a page with more and no cursor returns what the walk read — both as `complete: false`. `total` is the set's size when complete, the route's `total` (possibly `null`, never shown as 0) when partial.
- **`readQueueSnapshot(get, {pageLimit, endedLimit})`** → `{pending, pendingTotal, pendingComplete, ended, endedTotal, flags}`: page 1 is the unfiltered `?limit=pageLimit` read the surfaces always made. (A) no more rows → done; (B) page 1 reached an ended row → every pending ask is in it, and the ended window is topped up from `offset=pageLimit`; (C) page 1 is all pending → `readPendingQueue`, then the ended window from `offset = pending − 50` (an ask the later read shows ended leaves the pending set). Merges dedupe by id; any null input total gives a null `endedTotal`; an offset is never null (axios drops a null param).
- **Order it relies on** — offset mode lists every pending row before every ended row, ended newest-ending first (`db/operator_queue.py::list_items`), pinned by `tests/unit/test_3302_queue_list_order.py`. A cursor walk orders differently (rows ended in its last 5 minutes sort with the pending), so only `status=pending` is ever walked.

| Surface | Read |
|---|---|
| Operations (store `fetchItems`) | `readQueueSnapshot({pageLimit: 200, endedLimit: 200})`; subtitle "N pending responses (S shown)" when partial, Resolved tab "N resolved · latest 200 shown" |
| NavBar badge (off Operations) | `fetchCounts`: `status=pending&limit=1` + `priority=critical` → `total`; on mount and on every queue event |
| Fleet grid chips (`stores/fleetGrid.js`) | `readPendingQueue`; a partial read keeps the last complete map for 5 minutes (`OP_QUEUE_PARTIAL_GRACE_MS`), then shows the partial one; overlapping triggers share the read |
| `/m` Queue tab | `readQueueSnapshot({pageLimit: 100, endedLimit: 5})`; "Showing N of T pending" below the cards when partial; a partial read never prunes per-card state |
| Agent Overview "needs attention" | `?agent_name=X&status=pending&limit=1` → `total` (was `/agents/{name}` `count`, a page length); an unverified `total` is answered exactly — the page's rows when it has no more, else one read of the agent's pending asks |
| Self-change permission requests | `readPendingQueue({agent_name})` |

Cost: a normal queue is one request (unchanged); pending asks plus history past 200 rows is two; ≥ 200 pending is three or more.

Guards that keep the multi-request read honest: every queue read goes through `utils/boundedHttp.js::http` (30 s — the reads are one-at-a-time, so a request that never settled would hold every later one); a read overtaken by an acknowledged write is read again (up to twice) so a refetch after a 409 shows what the agent changed; `/m`'s 15 s poll skips while a queue read is still in flight (answers and pull-to-refresh still call it directly); the NavBar's mount read is deferred a tick and skipped while a list is live, so on Operations the list read is the first queue request; the Overview answers an unverified `total` exactly — the page's own rows when it has no more, else one read of the agent's pending asks, written only while the page still shows that agent — never with the number already on screen, because the panel is reused across agents; a count read that lands after a list went live is dropped, because the list read owns the counts then.

### NavBar Badge

`src/frontend/src/components/NavBar.vue`:

- Single "Operations" link (`to="/operations"`, active when `$route.path === '/operations'`). Replaces the former separate Health (`/monitoring`), Ops (`/operating-room`), and Executions (`/executions`) links (#1109).
- Imports two stores: `useOperatorQueueStore`, `useNotificationsStore`
- **Combined count**: `combinedOpsCount = operatorQueueStore.pendingCount + notificationsStore.pendingCount`
- Badge shows `combinedOpsCount` with max display of "99+"
- **Critical detection**: `hasCriticalOpsItem = operatorQueueStore.criticalCount > 0 || notificationsStore.hasUrgentPending`
- Color: `bg-red-500 animate-pulse` when `hasCriticalOpsItem`, otherwise `bg-orange-500`
- Badge hidden when `combinedOpsCount === 0`
- NavBar starts polling for notifications (60s) on mount, stops on unmount
- NavBar reads the queue's two counts on mount (`operatorQueueStore.fetchCounts()`, #3302) — before that the badge's queue part was 0 on every page but Operations until a queue event arrived. Deferred a tick and skipped while `listLive` (NavBar mounts before its page, and on Operations the page's list read covers the counts — so the list read stays the first queue request); skipped for a Workspace-only role
- **Removed** (#1109): the separate Executions running-count badge (running count now lives inside the Executions tab's "N running now" strip). Earlier: standalone Events bell icon and Alerts bell icon.

### UX Behaviors

1. **5-tab layout** -- Needs Response, Notifications, Health (admin-only), Executions, Resolved. Operator card-feed tabs show a count badge when > 0. Tabs toggle by `v-if` so each panel's store-owned polling tears down on tab-leave.
2. **Deep linking** -- `?tab=` query parameter selects the active tab; `switchTab()` updates URL via `router.replace()` (line 168-170)
3. **Dynamic subtitle** -- Shows combined summary like "3 pending responses, 2 notifications" or "All clear" (computed `subtitle`, line 152-165)
4. **Auto-expand first item** on page load -- store rule `maybeAutoExpand()` (#1927), evaluated by `Operations.vue` immediately and on every open-set change; once per armed episode, so a poll delta / WS arrival / remount never re-expands a card the operator collapsed (design-system p5); re-arms when the queue drains to zero. (Before #1927 a bare `watch(openItems.length)` re-expanded on every delta.)
5. **Auto-advance** after responding -- next open item expands automatically (store `respondToItem` line 119-122)
6. **Collapse on click** -- X button in QueueCard header (`@click.stop="store.toggleExpand(item.id)"` line 52)
7. **Context collapsible** -- "Show details" toggle in QueueCard (line 70-94)
8. **Combined badge in NavBar** -- Orange when any items pending, red+pulse when critical queue items or urgent notifications
9. **Polling fallback** -- 10s interval from Operations.vue (container level) for queue items, 60s for notifications (via NavBar). Health/Executions panels own their own polling, torn down on tab-leave.
10. **Form reset** -- `watch(isExpanded)` in QueueCard resets selectedOption, responseText, showContext on collapse (line 191-197)
11. **Manual refresh** -- Refresh button next to tabs (`Operations.vue`). Shows spinning icon (`animate-spin`) while `store.loading` is true. Calls `store.fetchItems()` and `notificationsStore.fetchPendingCount()`. Disabled during loading. Positioned via `ml-auto` to sit at the right edge of the tab bar.
12. **Notifications tab features** -- Agent/type/priority/status filters, show-dismissed toggle, bulk acknowledge/dismiss (in the list header, #3451), select-all, expandable messages, load-more pagination, stats cards (pending/acknowledged/total/agents)
13. **Clear All** (#1017) -- Per-tab button on operator tabs only (Needs Response / Notifications / Resolved; hidden on Health/Executions and when the tab has nothing to clear). Always confirms via `ConfirmDialog` with blast-radius copy (e.g. Needs Response: "agents waiting on them will be told their requests were cancelled... affects all operators of these agents"). Needs Response sends only the **rendered** `openItems` ids, so a sync-loop race can never cancel items the operator never saw.
14. **Bounded lists** (#3451) -- On Needs Response, Notifications, Executions and Resolved the page is the window: the list scrolls in its own `BoundedRegion` (keyboard-focusable, one axis) and never grows the page; the header, tabs, stats, filters and stated totals stay put; Load more is the last thing in the scroll. The list keeps a 20rem floor — below that the page scrolls by the shortfall only, never by item count. The region wraps each tab's whole state chain, so a poll, a WebSocket refresh or Load more keeps the node and the reader's row (scroll anchoring absorbs a row filed above them); a filter change starts the list at its first row. Measured before the fix: 14,350 / 7,430 / 5,305 / 21,855 px page heights on a seeded queue; after: the window.

---

## Backend Layer

### Registration

**`src/backend/main.py`**:
- Router import: line 70 -- `from routers.operator_queue import router as operator_queue_router, set_websocket_manager as set_operator_queue_ws_manager`
- Sync service import: line 82 -- `from services.operator_queue_service import operator_queue_service, set_websocket_manager as set_opqueue_sync_ws_manager`
- WebSocket manager injection: line 193-194 -- `set_operator_queue_ws_manager(manager)` and `set_opqueue_sync_ws_manager(manager)`
- Router registration: line 357 -- `app.include_router(operator_queue_router)`
- Service start (lifespan): line 254-258 -- `operator_queue_service.start()`
- Service stop (lifespan): line 290-294 -- `operator_queue_service.stop()`

### Endpoints

**Router**: `src/backend/routers/operator_queue.py` (311 lines)

Prefix: `/api/operator-queue`, Tags: `["operator-queue"]`

All endpoints require JWT authentication via `get_current_user` dependency. Per-caller agent scoping comes from `_accessible_set()` (line 60-70): returns `None` for admins (no filter) or a `Set[str]` of accessible agent names (possibly empty) for regular users — the tri-state contract is threaded down into the DB layer for the bulk endpoints.

| Method | Path | Handler | Line | Description |
|--------|------|---------|------|-------------|
| GET | `/api/operator-queue` | `list_queue_items()` → `operator_queue_service.list_for_principal()` | 144-198 | List with filters: status, type, priority, agent_name, since, limit (1-500, default 100), offset. Rows hidden by Clear All are excluded (`cleared_at IS NULL` default in `list_items`, #1017). trinity-enterprise#815: `agent_names` (repeatable, ≤ 500, narrowing only) and `cursor` (`start` or a `next_cursor`: the opt-in keyset walk); an agent key is narrowed to `{self} ∪ agent_permissions` before the limit; the response adds `total`, `has_more`, `next_offset`, `next_cursor` and `warnings` when `total` is not verified or a walk cannot page past a row (see [Complete broad list](#complete-broad-list-and-the-cursor-walk-trinity-enterprise815)) |
| GET | `/api/operator-queue/stats` | `get_queue_stats()` | 109-115 | Counts by status/type/priority/agent, avg response time, responded today |
| POST | `/api/operator-queue/bulk-cancel` | `bulk_cancel_queue_items()` | — | (#1017) Cancel a list of still-pending items in one call. Body `{ids: [...], reason?}` (1-500 ids; `reason` ≤ 500, #611); ids are deduped order-preserving so the `skipped` count is honest. Only listed ids are touched; non-pending/inaccessible ids are skipped. **A person only** (403 `person_required`, #611). Through the ask sink: one `batch_id` stamped on exactly the rows this sweep flipped, ONE `bulk_cancel` audit row (the ids actually cancelled + `batch_id` + `has_reason`), ONE `operator_queue_cleared` trigger (`scope`, `count` — no operator email), ONE ending event to the observers. Returns `{cancelled, skipped, batch_id}` |
| POST | `/api/operator-queue/clear-resolved` | `clear_resolved_queue_items()` | 158-204 | (#1017) **Hide** terminal items (`acknowledged`/`cancelled`/`expired`) by setting `cleared_at` — NOT a DELETE (a delete would be resurrected by the 5s sync loop; see DB layer). `responded` rows are kept visible so the sync write-back can still deliver the answer. Actual row deletion is deferred to the retention sweep (#1142). Body `{agent_name?}` (403 if inaccessible). Idempotent — empty match returns `{cleared: 0}`. Audit-logged (`clear_resolved`), broadcasts `operator_queue_cleared` (`scope: "resolved"`) when `cleared > 0` |
| GET | `/api/operator-queue/{item_id}` | `get_queue_item()` | 207-218 | Single item by ID; 404 if not found (does NOT filter on `cleared_at` — hidden items remain fetchable by id) |
| POST | `/api/operator-queue/{item_id}/respond` | `respond_to_queue_item()` | — | Submit operator response; a platform-minted row lands `acknowledged`, not `responded` (#2372). **A person only** (403 `person_required`, checked before the row is read, #611). Validates status=pending (400), divergence (409 `item_diverged`, #2915), the offered option (422, #2376 — enforced by the ask sink), or the reserved `(something else)` with an instruction in `response_text` (422 `instruction_required` / `reserved_value` / `not_off_menu`, #3242; `response_text` ≤ 4000); the sink's CAS writes the answer + ledger; 409 on a lost race (#1017) and 409 `expired` when the deadline passed before the poller swept (#611); audit `answered`, thin `operator_queue_responded`, the ent#329 resume |
| POST | `/api/operator-queue/{item_id}/cancel` | `cancel_queue_item()` | — | Cancel pending item. **A person only** (#611). Optional body `{reason}` (≤ 500). Validates status=pending (400); the sink's CAS writes the cancel + ledger; 409 on a lost race (was a silent 200); audit `cancelled` (`has_reason`, never the text), thin `operator_queue_cancelled`, the ending wake |
| POST | `/api/agents/{name}/operator-queue/{request_id}/withdraw` | `withdraw_my_ask()` (`agent_router`) | `OperatorAskWithdraw` | (ent#901) The agent ends its OWN pending ask with a reason, no successor — same identity gate as `get_my_ask`; `ask_service.withdraw`; 404 `ask_not_found` / 409 `ask_ended` / 422 `invalid_reason`; 200 `replayed` on a repeat |
| GET | `/api/agents/{name}/operator-queue/{request_id}` | `get_my_ask()` (`agent_router`) | — | (#611) The agent's OWN ask by its own `request_id` — only as itself (`get_self_acting_agent`: agent key == name, system key == `trinity-system`; any other principal or name → one uniform 403 `agent_identity_required`, then `AuthorizedAgent`'s uniform 404). Ignores `cleared_at`. Redacted projection (`_READBACK_FIELDS`: no person email, no `resolved_to`); a row about a person (`is_about_a_person`) is the same 404 `Ask not found` as an unknown id (trinity-enterprise#751, #780) |
| POST | `/api/agents/{name}/operator-queue` | `raise_my_ask()` (`agent_router`) | — | (#611 PR B) The agent raises an ask as itself (the same `get_self_acting_agent` gate). Body `OperatorAskCreate` (`extra="forbid"`) into `ask_service.raise_ask`; **201** with the receipt, **200** replaying the first receipt, named 422 / 429 refusals as `{code, message, …}` — see [Raising an ask](#raising-an-ask-trinity-enterprise611-pr-b) |
| GET | `/api/operator-queue/agents/{agent_name}` | `get_agent_queue_items()` | 296-311 | Items for specific agent with optional status filter, limit (1-500, default 50) |

**Route ordering**: the static `/bulk-cancel` and `/clear-resolved` routes are registered BEFORE the `/{item_id}` catch-all (Architectural Invariant #4).

**Request models** (line 36-53):
```python
class OperatorResponse(BaseModel):
    response: str
    response_text: Optional[str] = None

class BulkCancelRequest(BaseModel):          # #1017
    ids: List[str] = Field(..., min_length=1, max_length=500)

class ClearResolvedRequest(BaseModel):       # #1017
    agent_name: Optional[str] = None
```

**Respond endpoint flow** (line 221-270):
1. Fetch existing item from DB
2. Validate item exists (404 if not)
3. Validate item status is "pending" (400 if not)
4. Call `db.respond_to_operator_queue_item()` with response, user ID, user email
5. **Race check** (#1017, line 252-256): if the DB layer returned the `_status_conflict` marker (item left 'pending' between step 3 and the UPDATE, e.g. a bulk-cancel landed) -> 409 "Item is no longer pending (now '{status}') — response was not recorded" instead of a silent 200
6. Broadcast `operator_queue_responded` WebSocket event via `_websocket_manager`
7. Return updated item

**WebSocket broadcast payload** (line 259-268):
```json
{
  "type": "operator_queue_responded",
  "data": {
    "id": "<item_id>",
    "agent_name": "<agent_name>"
  }
}
```
Thin since trinity-enterprise#611 (listeners refetch); neither the answer nor who gave it rides on `/ws`.

**`operator_queue_cleared` broadcast payload** (#1017, line 146-153 / 195-202 — one event per bulk operation, not per item):
```json
{
  "type": "operator_queue_cleared",
  "data": {
    "scope": "pending|resolved",
    "count": 7
  }
}
```
The count only: a fleet-level trigger reaches every `/ws` connection and any key can mint a ticket, so the acting operator's email is on neither copy (trinity-enterprise#715).

### Sync Service

**File**: `src/backend/services/operator_queue_service/`

Background async service that bridges agent containers and the database. Global singleton instance at line 290.

**Constants**:
- `QUEUE_FILE_PATH = ".trinity/operator-queue.json"` (line 30)
- `DEFAULT_POLL_INTERVAL = 5` seconds (line 31)

**Poll cycle** (`_poll_cycle`):
0. **Leader gate (#1632)**: acquires/refreshes the `opqueue:leader` Redis lease (SET NX, TTL `max(3×poll-interval, 30s)` — a floor so one slow-writing agent's cycle can't expire the lease mid-cycle and flap leadership — own-lease-only refresh, fail-open to leader on Redis down — mirror monitoring #1464). A non-leader worker **returns immediately**, so under `--workers 2` only one worker syncs → no double-charge of the ingestion rate limiter, no double-broadcast of the flood alert, no double-scan of agent files.
1. Gets running agents via `list_all_agents_fast()` (lazy import from `services.docker_service`)
2. Filters to only `status == "running"` agents
3. Calls `db.mark_operator_queue_expired()` for items past `expires_at`
4. Concurrently syncs each agent via `asyncio.gather(*tasks)`

**Agent sync** (`_sync_agent`):
1. Creates `AgentClient(agent_name)` and reads `~/.trinity/operator-queue.json` via `client.read_file()` with 5s timeout
2. **Restart resilience**: If the file does not exist (e.g., container restart wiped filesystem), the service no longer returns early. Instead it creates an empty `queue_data = {"$schema": "operator-queue-v1", "requests": []}` and continues, tracking `file_exists = False`. This allows responded items in the DB to be reconstructed and delivered back to the agent.
3. **Oversized-file guard (#1632)**: if the file exceeds `OPERATOR_QUEUE_MAX_FILE_BYTES` (2 MiB) it is **not parsed** — one flood alert is emitted and the agent is skipped this cycle (C1 per-cycle DoS guard). Otherwise parses JSON and iterates the `requests` array (bounded to `OPERATOR_QUEUE_MAX_SCAN_PER_CYCLE` = 500 items/cycle).
4. **Ingestion caps (#1632)** — for each new `pending` request not already in DB (see "Ingestion caps" below): the reserved-id guard, the #3243 authoring caps (options / option length / `(something else)` lookalike / agent title — held as `invalid_options` / `invalid_title` with no row and no token, ids named on `platform.ingestion`), the #4599 credential hold (a new `type: "credential"` entry the reader chain or the kind's own raise checks refuse: held as `role_cannot_open_agent` / `no_person` / `invalid_credential` with no row, ids named on `platform.ingestion`), per-agent **pending-DEPTH cap** (`db.count_operator_queue_pending_for_agent`, primary), and per-agent + fleet **RATE cap** gate admission; an admitted item is field-hygiene-clamped (`_clamp_ingested_item`) then created via `db.create_operator_queue_item()` and added to `new_items`. A depth-held / rate-skipped / malformed-id episode emits **one** aggregated flood alert, and the file is told why (`platform.ingestion`, #3130).
5. For each request with `status=acknowledged`: marks acknowledged in DB via `db.mark_operator_queue_acknowledged()`
6. Broadcasts `operator_queue_new` WebSocket events for new items (line 156-171)
7. Broadcasts `operator_queue_acknowledged` WebSocket events for acknowledged items (line 173-184)
8. Checks for `responded` items via `db.get_operator_queue_responded_for_agent()` AND — only when `file_exists` (#1017) — recently terminal (`cancelled`/`expired`) items via `db.get_operator_queue_terminal_for_agent()` (created_at-bounded to the last 168h so the per-agent 5s query stays cheap; there is no per-status timestamp column; deliberately NOT filtered on `cleared_at` — hidden items still need their flip delivered). Passes both lists + `file_exists` to `_write_responses_to_agent()` (line 186-199).

**Response write-back** (`_write_responses_to_agent`, line 201-286):

Accepts `terminal_items` (#1017 — cancelled/expired) and a `file_exists` parameter (default `True`) to handle the case where the agent's queue file is missing after a container restart.

1. Builds lookup maps of responded items and terminal items by ID
2. Iterates agent's JSON requests, updates matching pending items with response data
3. **Terminal-status propagation** (#1017, line 235-238): file entries still in `status=pending` whose ID is in the terminal map are flipped in place to the item's DB status (`req["status"] = terminal_map[req_id]["status"]` — `cancelled` or `expired`) so the agent stops waiting on them (and so a stale 'pending' file entry can't resurrect the item if its row is ever purged). Terminal entries are **never appended** if missing from the file (unlike responded items) — there is nothing to deliver.
4. **Reconstruction of missing items** (line 242-260): For any responded item in the DB whose ID is not found in the agent's `requests` array (tracked via `seen_ids` set), the service reconstructs a full request entry from DB data and appends it to the `requests` array. Reconstructed fields include: `id`, `type`, `status` (set to `"responded"`), `priority`, `title`, `question`, `options`, `context`, `created_at`, `response`, `response_text`, `responded_at` — never `responded_by` (trinity-enterprise#715: the agent's file carries the answer, not who gave it; an entry written before keeps its old value). Platform alarms (`is_platform_minted`) are never reconstructed.
5. Writes updated JSON back to agent via `client.write_file(QUEUE_FILE_PATH, content, timeout=10.0, platform=True)`; on success logs "Wrote N responses and M terminal-status flips back to {agent}" (line 277-280)
6. Sets `status=responded`, `response`, `response_text`, `responded_at` fields in the agent's JSON (no `responded_by` since trinity-enterprise#715)
7. The agent server's `write_file` endpoint (`docker/base-image/agent_server/routers/files.py:360`) automatically creates parent directories (`mkdir(parents=True, exist_ok=True)`), so `.trinity/` is created if it doesn't exist.

**Platform-minted alerts have no agent audience (#2372).** A row whose `request_id` carries a reserved platform prefix (`is_platform_minted`) is never written into an agent's file, and an operator's answer is its terminal event: `ask_service.answer` passes `terminal=is_platform_minted(item)`, so the respond CAS writes `status='acknowledged'` + `acknowledged_at` (ledger still `answered` / `person`). The row is then cleared by Clear All and ages out under `operator_queue_retention_days`. Files written before ent#499 can still carry such an entry as `responded`; ingestion skips a reserved-prefix entry that is no longer `pending` without the #1631 WARNING (only a `pending` one can pre-create a row, and the WARNING stays for that). Rows already stuck were moved once by the dual-track heal `platform_alert_responded_heal` / Alembic `0093` (frozen prefix list, matched like `is_platform_minted`, never `LIKE` because of `val_`).

**WebSocket broadcast payloads**:

`operator_queue_new` (line 159-169):
```json
{
  "type": "operator_queue_new",
  "data": {
    "id": "<item_id>",
    "agent_name": "<agent_name>"
  }
}
```

The same two identifiers on the file ingest and on the ask path (trinity-enterprise#1856): the listener refetches the row over HTTP.

`operator_queue_acknowledged` (line 176-182):
```json
{
  "type": "operator_queue_acknowledged",
  "data": {
    "id": "<item_id>",
    "agent_name": "<agent_name>"
  }
}
```

**Lifecycle**: Started in `main.py` lifespan (line 254-258), stopped on shutdown (line 290-294).

### Sync honesty (#2915)

**Why.** A pending approval sat unseen for six days on a production instance: the agent had rewritten its entry (title, body, options, expiry) and later marked it `acknowledged` on its side, the platform kept the original snapshot and a `pending` row, and nothing on either side raised anything. Ingestion is create-only (an entry whose `(agent, request_id)` already exists is skipped), the acknowledge UPDATE matches only `responded` rows, and only `pending` / `acknowledged` file statuses were ever read — so every agent-side change after ingest was silent. The file contract is deliberately unchanged (an approval is frozen to the exact action the human read; corrections are trinity-enterprise#619, the native object is #611); the sync now **detects, records, refuses where it must, and audits**.

**Per-agent reconcile (`_sync_agent`).** One index read replaces the per-entry `exists()` probe: `db.get_operator_queue_sync_index_for_agent` returns full rows for pending + responded items and `{request_id: id/status/sync_state}` for every terminal row. Each file entry is classified against it:

| Entry vs row | `sync_state` | `sync_detail` |
|---|---|---|
| present, same content, `pending` (or our own `responded` write landed) | `confirmed` | — |
| present, content differs (`title` / `question` / `options` / `expires_at` / `type` / `priority` / `context` / `addressee`, compared through a pure fingerprint: the same caps and `create_item` defaults the row was stored with, canonical options JSON, normalised `expires_at`, `context` as canonical JSON with the platform's workspace-thread key stripped and the clamp's truncation marker as one sentinel; `addressee` only when the row resolved one, since that value is a roster decision, not a copy; on a `credential` row neither the addressee nor the stored destination is compared, both being platform-written, #4599) | `changed` | the changed field names |
| entry status set by the agent on a row that was never responded (`acknowledged`, `cancelled`, `withdrawn`, …) | `closed_by_filer` | the folded status (`[a-z_]{1,32}` or `other`) |
| open `pending` row absent from the file / file absent (a `responded` row the file lost is the write-back's business — it re-appends it the same cycle; a platform-minted alarm was never in the file and is never `missing`) | `missing` | `entry_missing` / `file_missing` |
| `pending` entry re-using a **terminal** row's id (the on-conflict create would return the old uuid silently — a phantom admit + "new" broadcast every cycle) — but only one this cycle's write-back will NOT flip (`awaits_terminal_flip` false: the flip already landed, the entry was missing, or the row is `acknowledged`). The reconcile runs before the write-back, so the ORIGINAL entry of a row the platform just cancelled or expired is still `pending` here and is not a re-use (#3024) | `stale_id` (on the terminal row) | the terminal status |
| the entry reads the terminal row's own status while the row reads `stale_id` (a flag set before #3024) | `confirmed` (audited `reconciled`) | — |
| read failed 3 cycles in a row (hysteresis; the 5 s read times out on a busy container), file unparseable / wrong shape (not an object with a `requests` list — read as unconfirmed, never as empty) / oversize, agent not running, Docker unreadable | `unconfirmed` | `timeout` / `unreachable` / `http_<code>` / `invalid_json` / `wrong_shape` / `oversize_file` / `agent_not_running` |

Writers are edge-triggered (`WHERE sync_state IS NULL OR != :v …`; the rowcount **is** the transition, never read-then-write, so two overlapping leaders cannot double-record); `last_confirmed_at` is refreshed by ONE batched UPDATE per agent per cycle for confirmed rows older than 60 s. An unparseable, wrong-shape or oversize file marks `unconfirmed` and **runs no write-back that cycle** — the previous path treated it as an empty request list and overwrote the agent's file with the reconstructed responses alone. A duplicated id in the file is reconciled once, on its first entry (two copies with different content used to flip the row every cycle). No file-derived state is ever written on a platform-minted row (the `unconfirmed` sweeps exclude the reserved id prefixes in SQL, `_not_prefixed`). `_poll_cycle` now reads the tri-state `docker_service.agent_container_states()` (`None` = Docker unreadable ⇒ nothing swept, nothing synced — the #2196 class), runs expiry **before** the "no running agents" return (an all-stopped fleet never expired anything), sweeps open rows of non-running agents to `unconfirmed:agent_not_running` (explicit empty-set branch, never `notin_([])`), marks every answer / terminal flip still owed to a non-running agent `undelivered:agent_not_running` (`db.mark_operator_queue_undelivered_for_stopped_agents`, edge-triggered, each transition audited `undeliverable` once — AC3: the row, not just the sync state, says the container cannot receive it), and broadcasts ONE thin `operator_queue_sync` per cycle when any row changed.

**Write-back (`_write_responses_to_agent`).** Re-reads the file immediately before writing, merges by id, and writes with `if_match=<sha256 of the UTF-8 text it read>`; the agent server's `PUT /api/files` writes atomically (tmp + `os.replace`) and answers **412** on a mismatch, so an entry the agent appended in between is refused-and-retried, never clobbered (an older agent server ignores the parameter and degrades to the narrowed window). Both sides hash the text the download endpoint serves (`errors="replace"`), so a stray non-UTF-8 byte cannot wedge delivery behind an endless 412. The check-then-replace on the agent server is not atomic against the agent's own unlocked `write_text`; a lock in the server alone would not close that window, and the single leader-locked poller is the only platform writer. A response is delivered **only into an entry that is still `pending` and whose content still matches the row** — an answer to a rewritten question is `undelivered:entry_changed`, to a closed one `undelivered:closed_by_filer` — **unless the human acknowledged the divergence at respond time** (`divergence_acknowledged_at`, stamped by the operator route and the portal answer when `acknowledge_divergence` is sent against a `changed` / `closed_by_filer` row): then the answer is written into the entry as it is now, a closed entry included (status → `responded`), so "send again to answer anyway" reaches the file. A previously landed answer is recognised by its own `responded_at` on the entry, never by the entry's status alone; and `db.mark_operator_queue_acknowledged` flips a `responded` row only when `delivery_state = 'delivered'`, so an entry the agent closed itself can no longer be read as an acknowledgement of an answer it never saw (a legacy answer delivered before #2915 self-heals: the write-back records it `delivered` on sight, the flip follows next cycle). A file that the cycle-start read had and the pre-write re-read does not is an agent mid-rewrite: nothing is written and nothing recorded that cycle; a file missing at both reads is reconstructed (the container-restart case). Terminal (cancelled/expired) flips are fetched by delivery state (`db.get_operator_queue_terminal_for_agent`: `delivery_state IS NULL OR 'undelivered'`, oldest first, capped 200, and **excluding `undelivered:entry_missing`** — a flip whose entry the agent already dropped can never land, stays recorded, and must not starve the rows that still can) instead of a 168 h `created_at` window, so a flip is attempted until it lands or is recorded (`undelivered:entry_missing`); the header's `undelivered_count` likewise excludes a dropped cancellation, which is recorded but is nobody's action. Platform-minted rows are `not_applicable:platform_minted` (whether still `responded` or already terminal — and they take NO part in delivery even when a pre-ent#499 file still carries them as `responded` entries; matching those flip-flopped delivered ↔ not_applicable every cycle on the first live run). **Upgrade-time one-off:** the first cycles after this lands record every pre-existing cancelled/expired row whose entry is already gone as `undelivered:entry_missing`, once each (edge-triggered; ≤200 per agent per cycle), so the header count is honest about history rather than silent about it. Every write outcome lands as `delivery_state` (`delivered` / `undelivered:<conflict|http_<code>|unreachable|timeout>`). The aging receipt (`platform.aging_since`, written once at the crossing, taught in the prompt's Operator Communication section) rides the same write — never a standalone write at ingest, which would race the agent's own turn.

**Refusal.** `POST /api/operator-queue/{id}/respond` and the portal answer return **409 `{code: "item_diverged", message, sync_state, sync_detail}`** while `sync_state ∈ {changed, closed_by_filer}` unless the body carries `acknowledge_divergence: true` (`OperatorResponse` / `WorkspaceAskAnswer`; MCP `respond_to_operator_queue` takes the same parameter). The store treats it as a verb outcome: refetch (the badge now renders), keep the card open, show `InlineError` beside the controls, and the next Send carries the acknowledgement.

**Aging.** `operator_queue_aging_hours` (ops setting, default 24, `0` disables, validated 0–8760, admin-gated `GET/PUT /api/settings/ops/config`, edited in Settings → Operations through `components/settings/OperatorQueueAgingSetting.vue` on the `BaseInput` primitive). `operator_queue_service.is_aged` / `annotate_aging` compute `aging` + `aged_since` once, server-side, for the list/get routes and the portal projection; the frontend renders, it never recomputes.

**Escalation = a visible count.** The list response carries `undelivered_count` and `closed_by_filer_count` (`db.count_operator_queue_flags`, access-scoped); the Operations header renders both and offers **Cancel N closed by agents** — the existing bulk-cancel over the `closed_by_filer` pending ids, through the same `ConfirmDialog`. No queue item is minted about queue items.

**Audit** (`platform_audit_service`, `event_type=operator_queue`, `source=system`, target = the row uuid, details = ids and enums only): `ingested` · `diverged` (→ changed / closed_by_filer / missing / stale_id) · `reconciled` (diverged → confirmed) · `written_back` · `undeliverable`. The `confirmed ↔ unconfirmed` flap is never audited: a fleet restart writes zero rows.

**Surfaces.** ONE rule, `utils/operatorQueue.js::queueSyncBadge(item)` → `{label, variant, title} | null`, rendered as a `BaseBadge` by `QueueCard`, `ResolvedCard` and `PortalAsks` (which reads it through `workspaceAskBadge`: the same rule minus `unconfirmed`, platform bookkeeping a Workspace reader cannot act on — ent#610 §3g B5), and as a currentColor pill in `/m` (`MobileAdmin.vue`, so its colour count cannot move). The portal projection (`WorkspaceAsk`) exposes a coarse `sync ∈ {confirmed, changed, closed, unconfirmed}` + `aging` only — no reason, no poller timestamp.

**Residuals (registered in the debt inbox, owned by trinity-enterprise#619/#611):** `closed_by_filer` rows still count toward the #1632 depth cap until cancelled; a response undelivered because the entry changed *after* the answer (with no acknowledgement to carry) has no re-answer path — narrowed by #611: the agent reads the answer back by its own `request_id` (`get_my_ask`); a re-ask with a reused id after `acknowledged` is swallowed by #1631's design; the four remaining string-prefix workspace guards in the agent server's files router; a NUL byte in a `path` is an unhandled 500 there.

**Tests.** `tests/unit/test_2915_operator_queue_sync_honesty.py` (the seven divergence fixtures, hysteresis, no write on invalid JSON or a wrong-shape file, tri-state sweep, one broadcast per cycle, write-back gating and `if_match`, the pre-write re-read, the vanished-file guard, acknowledged delivery into a rewritten and into a closed entry, first-wins duplicates, the extended fingerprint, the stopped-agent delivery sweep, aging receipt once, fingerprint stability, and the accessors on a real migrated SQLite — delivered-only acknowledge, platform-row exclusion, terminal ordering, header-count exclusion); `tests/unit/test_2915_agent_server_files_if_match.py`; `src/frontend/tests/unit/operatorQueueSyncBadge.spec.js` (rule + store 409 flow), `queueCardSyncBadge.spec.js` (mounted), `operatorQueueAgingSetting.spec.js` (mounted).

### Endings (trinity-enterprise#611)

**Why.** An ask ends in exactly one of three ways — answered, cancelled, expired — and before #611 five write sites ended one, each with its own subset of side effects: single cancel recorded no actor, audited nothing, broadcast nothing and woke nobody; respond audited nothing; expiry never broadcast; bulk-cancel audited the ids it was ASKED to cancel. No surface could say who ended an ask or when (ResolvedCard showed `created_at` as the ending time), and an agent with no next turn waited forever on a cancelled ask. And an agent-scoped key resolved to its owner, so an agent could answer or cancel any ask its owner could reach — its own approval included — recorded as the owner.

**The ledger.** Written in the SAME compare-and-set UPDATE that flips `status`, so a writer that loses the race records nothing: `disposition` (`answered | cancelled | dismissed | expired` — `dismissed`, trinity-enterprise#748, rides `status='cancelled'`), `disposed_at`, `disposed_by` (`person | timeout`, plus `platform` for a platform alert the platform itself ended — #3130/#3246 — and `agent` only for an agent replacing its OWN pending ask, #3247), `disposed_by_email` (NULL for timeout), `disposition_reason` (the operator's optional cancel reason, ≤ 500; on a timeout, `outcome_unknown` for an approval whose action the platform did not hold — see below), `batch_id` (one uuid per bulk sweep). Nullable, no backfill — a row that ended before the ledger reads from `status`, and no surface presents its `created_at` as an ending time. The same migration (`operator_queue_ask_object` / Alembic `0076_operator_queue_ask_object`) adds `raised_by`, `channel`, `to_role`, `resolved_to`, `proposal`, `supersedes_expired` for PR B (agent-raised asks); the file poller already stamps `channel='file', raised_by='agent'` as keyword-only arguments — never read from the agent's entry. `expires_at` is stored ISO-Z at the sink (Invariant #16; an unparseable value is kept verbatim so the #2915 fingerprint never reads it as a rewrite).

**The writers** (`db/operator_queue.py`): `respond_to_item` (CAS adds `expires_at IS NULL OR expires_at > now` — a late answer returns `_status_conflict` with status still `pending`); `cancel_item(item_id, *, disposed_by_email, reason, disposition='cancelled')` (CAS; a lost race returns `_status_conflict`; `disposition='dismissed'` for the addressee's Dismiss, anything else is a `ValueError`); `bulk_cancel_items(…, *, disposed_by_email, reason) → {batch_id, rows}` (one UPDATE stamps the sweep's own `batch_id`, the re-select `id IN (:ids) AND batch_id = :b` is exactly the winners — dialect-agnostic, no RETURNING); `mark_expired() → rows` (bounded candidate select, then per-id CAS — overlapping leaders end each row once).

**An expired approval says whether its action was held (trinity-enterprise#844).** The clock ends a pending ask on its deadline alone. Only a gated-skill approval (`raised_by='gate'`) names an action the platform holds — expiry runs nothing. Every other approval (an agent's, native or file, or a legacy NULL-raiser row) names an action the agent holds, so a deadline passing cannot say whether the agent went ahead unanswered; without a marker that ending read exactly like a stale ask nobody acted on. Both timeout writers — `mark_expired` and #3247's in-transaction expiry of a past-deadline predecessor — write `disposition_reason = 'outcome_unknown'` for such a row from one SQL `CASE` (`db/operator_queue.py::_TIMEOUT_REASON`) inside the same CAS, so only the winner records it; questions, alerts and gate approvals stay NULL, and rows that ended earlier are never rewritten. `ask_service.expire` adds `outcome_unknown: true` to that row's `expired` audit details (a boolean — no reason text in an audit row). Operations, the queue detail and /m word it through `queueEndingText` ("Expired — nobody answered in time; whether the action went ahead is unknown", `TIMEOUT_ENDING_REASONS`), and ResolvedCard never prints a timeout's token as a note. The API rows and the agent readback already carry `disposition_reason`; the Workspace projection does not. Pinned by `test_ent844_expired_approval_outcome.py` and `operatorQueueOutcomeUnknown.spec.js`.

**The sink** (`services/ask_service.py`): `answer(item, …)` (runs the #2376 offered-option check first — with the #3242 reserved `(something else)` branch and the `not_off_menu` refusal on a platform-minted approval — the one writer of an answer), `cancel`, `bulk_cancel`, `expire`. Each: CAS writer → one audit row per transition (`answered` · `cancelled` (+`has_reason`) · `bulk_cancel` (+`batch_id`, the cancelled ids) · `expired` (`source=system`); ids and enums only) → ONE thin trigger (`operator_queue_responded` / `operator_queue_cancelled` agent-keyed; `operator_queue_cleared` count-only for a sweep; expiry sends none — the poll cycle's one `operator_queue_sync` covers it, its reset now sits above expiry) → the ending observers (`register_ending_observer`), handed only the CAS-won rows. Synchronous: the portal's answer route is a plain `def` on a worker thread, so the audit and broadcast hop to the loop through `operator_resume_service.spawn_on_loop` and are never awaited. That hop works from EVERY thread origin (#3246): the loop thread, an anyio worker (Starlette's threadpool), and — since the headroom sweep and the skills reconcile end platform alerts through `asyncio.to_thread`, the loop's default executor, which anyio does not own — any other thread while the host loop runs, via `call_soon_threadsafe` on the loop `main.py::lifespan` captures first (`remember_host_loop`) and every on-loop spawn refreshes. With no loop to hop to it still raises, never a silent no-op (pinned by `test_3246_platform_alerts_thread_origin.py`). `_broadcast_payload` names each trigger so the ent#467 `/ws` guard reads it.

**Only a person ends an ask — with one exception, the agent's own replace (#3247, below).** `dependencies.reject_non_person_principal` (an allowlist over `mcp_scope ∈ {None, "user"}`, no `agent_name`/`connector_agent`/`portal_delegate`; a principal with no scope attribute fails closed) guards respond, cancel and bulk-cancel before anything is read → 403 `person_required`. The Workspace answer (`client_portal/asks/router.py`) holds its platform principals to the same rule: `get_portal_principal` sets `PortalPrincipal.is_person` from `is_person_principal`, so a system-scoped key keeps its Workspace read breadth (#2198) but its answer is refused with the same 403 before the row is read.

**An approval that runs as the approver's own turn (trinity-enterprise#1437).** The answer wake continues the asking turn (trinity-enterprise#1225), so the owner's approval of an ask a shared person's turn raised woke a turn with no shell and ran nothing. `operator_resume_service.maybe_dispatch_resume` now asks `approver_run_service.decide` first (after the wake switch, the stopped-agent check and the idempotency claim). It lifts the agent's own approval (`raised_by=agent`, `channel=mcp`, not raised in a room) whose Proposed action is plain (every value text, printable — no control, format or Unicode default-ignorable character —, no number-like key, no run of blank lines), answered with its FIRST option (plain — no tag, link, entity or markdown styling — and not reading as a refusal, an English keyword list), not through a diverged card, by an answerer recorded by account (`responded_by_id`) who may decide it now (`approver_run_service.approver_for`: the agent's owner or an admin, active — `turn_tier_service.owner_tier_person` —, or a seated decider, below), at most 24 h ago, for a raising turn the platform can read whose wake, as it would run for THIS answerer, could not run the action (`_wake_does_it`): for the owner or an admin a shared person's turn, their schedule's, a visitor's with the visitor shell off, or another person's turn answered from the approver's Workspace discussion chat (that wake rates a shared person with nobody behind it). The answerer's own ask never lifts: their own turn goes on, at every door. Then it dispatches `approved_action` instead of the wake: a new turn under the id `ar-<ask id>` (the primary key makes it once, across workers, restarts and the claim's expiry), whose row names the approver (`source_user_id`) and nothing else, so `_person_tier` rates it as theirs. It carries no continuation link, no channel stamp and no email. It is told the proposal's rows, the chosen option and the approver's note (followed as part of the approval), never the title or the question, which the card renders as markdown. It is never retried: a start that failed is a FAILED row; a row that could not be written leaves the answer owed for the next start. Its row records the agent's subscription, as every turn's does (SUB-004). Its reply is posted afterwards from the terminal fan-out (`event_dispatch_service._terminal_side_effects` → `approver_run_service.report_on_terminal`), once per thread, to the requester's own Workspace chat and to the approver's discussion chat (`channel_completion_report.deliver_to_workspace_chat`, re-checking the block list, the roster and the thread's agent), or to the requester's web Chat tab thread (whether the reply is theirs is read from the raising turn's kind — `_chat_turn`: a person's own `chat` or `manual` turn, no agent, channel or schedule — never from the thread link, which `/task` writes only when that turn ends; the reply reaches the thread the raising turn was saved to if it was saved by the time the run ends, still that person's on this agent, who can still open it: `chat_persistence_service.post_platform_turn_reply` with no cost or context figures, and its `chat_response_ready` trigger); a failed run posts the person-safe sentence. An approval older than 24 h lapses: the requester is told, and the agent gets today's wake. The run is told who reads its reply (`_reply_line`): the requester when the asking turn was their own, or when the targets cannot be read at dispatch; never the narrower line by default. A turn that only listed the answer in its Execution Context, at any tier, does not consume it (`_carried_by` → `runs_as_approver`): the run, or its lapse, is the platform's to deliver; every other listed answer is carried as before. `approved_action` keeps the shared auto-memory off (`memory_subject.NEVER_TRIGGERS`), is never pulled (`pull_pilot.PULL_UNPULLED_TRIGGERS`; on a pull pilot it is not queued at capacity either), and is bucketed with the queue (`_TRIGGER_BUCKETS`; the Executions filter takes it). It is not in `_AUTONOMOUS_TRIGGERS`: its message opens with the platform's frame, never with a slash command, so the unresolved-command alert cannot apply. The card says it before the answer, to a viewer who may answer it (`ask_service.may_end`): `approval_run` on the person row (never the machine row) and on the Workspace projection (a platform viewer only), rendered by `utils/operatorQueue.js::approvalRunNotice` on Operations, `/m` and the Workspace Inbox, with the Proposed action uncapped; a spoken yes in a Workspace call never answers such an ask (`portalDirectCall.voiceMayAnswer`). The `answered` audit row records the credential (`answered_via`: `platform_session`, `mcp_key:<scope>`, `portal_session:<minted_by>`); the dispatch row adds `run_as`, `approved_by` and `origin_execution_id`. **A seated decider's yes (trinity-enterprise#1675).** After the owner's check, `approver_for` asks whether the answerer's own turn rates `(owner, seat, them)` now (`turn_tier_service.seated_tier_person`: seated, the owner's `primary_reach` on, can open the agent, active) and whether they decide what the card names (`role_addressing.decides`: their account's email is in `resolved_to`, the seat provider's `people_for` / `people_for_role_id` lists them for the `to_role` now — primary, approver or `role:<id>`, never `operator`, `viewer`, `project` or no role, and a canon role counts deciding kinds only —, and `agent_reach` is True). Then `Approver(person, fenced=True)`: the run is the same `approved_action` row, rated live `(owner, seat, them)` — commands, with the owner-only fence closed — and told so (`SEATED_FRAME_LEAD`: whose turn it is, and that settings, credentials, keys, sharing and standing work stay with the owner). A seated decider's answer to anybody else's ask always lifts (their wake could not stand as that turn); their own ask continues their own turn (`turn_tier_service.is_own_turn`: the same account — `source_user_id`, the Workspace email's account or the door's matched account — and the same live rating; it RAISES when the turn cannot be read, and `decide` then lifts nothing). At the discussion door the wake records the continuation link only for the answerer's own ask (`operator_resume_service._own_ask_link`), so the owner's and a seated person's own turn goes on with their reach and a share-only person's without; every other answer from that chat keeps today's link-less wake. A wake that follows a first-option answer which did not lift records why on its `operator_resume_dispatch` audit row (`lift_refused`: `not_a_decider`, `decider_without_reach`, `wake_has_shell`, `too_old`, …). The card's `approval_run` carries `reach` (`owner` | `seat`), asked cheapest first (the memoised owner check, then only for a viewer the card was put to the memoised seated check and the role); a viewer who decides it without seat reach reads `limited` with `reason: answerer_without_access`, `reach: none`. The receipt is computed from who may answer (`_answerers`: `resolved_to` and, unless `ask_service._seat_fenced`, the owner): `approver` when one of them lifts, else null when one of them wakes a turn that can run it, else `limited` with the proposal's reason or `answerer_without_access`. The card names an ask raised in a run the owner set up by its kind (`a reminder`, `a loop`, `an event`, `a webhook`, `the platform`, else `the agent's own run`), never `a visitor`. Stated limits: a provider-rated member does not lift (no switch, no fence); an action only the owner may take is refused on a seated decider's run; an approved action that needs a gated skill is stopped by the gate; a pending ask to the approver stays with the person it was put to when the approver is replaced; a seated decider hears the reply only when they discussed or raised the ask; files the run shares reach no one; Slack, public-link and schedule requesters see no reply; the run follows only the frame and the approver's reading, so a shared person can prepare workspace files the turn may read; an answer through an owner's or admin's own key lifts with no card, so an automation holding such a key and reading the queue is an injection target.

**The wake (default observer, `_wake_filer`).** For every agent whose owner has not switched the wake off — ON by default since abilityai/trinity-enterprise#1108, `get_operator_resume_enabled` reads NULL as on and 0 as the owner's OFF; new agents are registered with NULL explicitly because an upgraded SQLite column keeps its baked `DEFAULT 0` (one flag read per agent per event; the spawned work re-reads it at spend time). Answered → the ent#329 `spawn_resume_dispatch`, one per ask, trigger `operator_response`. Cancelled / dismissed → `spawn_ending_dispatch` (an EXPIRY wakes nobody — merge-train ruling on abilityai/trinity-enterprise#1108: with the wake on by default, the sweep spending an owner's turn for a timeout nobody chose is out; `_wake_filer` returns before the spawn, and the expired row is still announced and read on the next turn): ONE turn per agent per event (a sweep of one agent's 25 asks is one turn), trigger `operator_ending`, idempotency key `operator_ending:{agent}:{sha256(disposition + sorted ids)}`. Neither wake puts a person on the run: no `source_user_email` (trinity-enterprise#886, the ent#715 rule that a return path withholds the person). The wake is rated as the turn that raised the ask when the answerer may stand as that turn, and fails closed otherwise (trinity-enterprise#1225); a wake for an ask that recorded no turn names nobody and is rated a shared person with nobody behind it, with no shell whatever `visitor_shell` says and whoever answered, the owner included; it cannot place a phone call either, and with the switch on, while it runs, the agent's other runs are refused owner-tier routes (`architecture/security.md` §5g). Who answered or ended the ask is recorded in the queue row (`responded_by_email` / `disposed_by_email`) and the `operator_resume_dispatch` audit row. A discussed-ask resume still serves the addressee's seat (ent#814): `task_execution_service.served_person_for_row` reads it off the row's Workspace stamp (`source_channel='portal'` + `source_channel_client`), and both the push and the pull composer call it. The seat is never rendered. `skill_gate_service._dispatch_approved` drops a `source_user_email` frozen on an `operator_response`/`operator_ending` gate request. Skipped: platform-minted rows (ent#499), rows the agent already closed (`sync_state = closed_by_filer`), agents that are stopped or missing (audited `operator_resume_dispatch` status `skipped_not_running`; Docker unreadable ⇒ attempted). **Delivered when next able (abilityai/trinity-enterprise#1108 AC #4).** The answer wake checks the container first, like the ending wake: a stopped or missing agent's ask is stamped `operator_queue.wake_state = pending` ("agent not yet woken": the receipt's and the Workspace card's `wake_state`, the inbox line "Agent not yet woken — it picks this up when it next runs."), a dispatch that raised before a turn ran is stamped the same, and a wake that produced a turn is stamped `woken`. The agent-start path (`lifecycle.start_agent_internal`, the fire-and-forget hook beside the ent#477 refresh) spawns `operator_resume_service.redispatch_pending_wakes`, which first awaits agent-server readiness through `lifecycle.wait_for_agent_ready` (the container is "running" before the server answers; a start that never becomes ready within `AGENT_READINESS_TIMEOUT_S` dispatches nothing and leaves every row `pending`, logged once), then re-dispatches each `pending` answered ask ONCE through `maybe_dispatch_resume` (the ent#329 idempotency key is the ask's, and a second start finds nothing `pending`). A result in a `NO_TURN_ERROR_CODES` class — spelled from `TaskExecutionErrorCode`: `network` (the container was never reached), `capacity` (slots AND the durable backlog full), `circuit_open`, `ephemeral_exhausted`, `auth`, `billing` — means no turn started on the agent: the ask stays `pending` and the idempotency claim is RELEASED (`fail`, not `complete`) so the next start can re-dispatch; every other failure, a `timeout` included, is a turn that ran, reads `woken`, and is reported by its execution row. At capacity the wake is not rejected: both wakes dispatch with `execute_task(queue_on_capacity=True)`, the producer's opt-in (pilot or not) that makes `build_pull_queue_payload` hand `capacity_manager.acquire` the `queue_persistent` payload, so the turn lands on the agent's durable backlog (`BacklogService`), the push drain runs it when a slot frees, and `dispatch_and_await_terminal` waits out the queue for the real terminal. The Execution Context `ended_asks` line is the belt-and-braces path, marked at the TERMINAL, never at compose time (composing proves nothing reached the agent — a schedule firing at a stopped agent composes, the HTTP call fails, and a compose-time mark would drop the wake silently): `compose_system_prompt` hands the answered asks the line LISTS (`carried_answer_wakes`: the first `MAX_ENDED_ASKS` rows, never the overflow row) to `operator_resume_service.note_carried_wakes`, keyed by execution id, and `mark_carried_wakes` — hung off `event_dispatch_service.spawn_task_terminal_event`, the fan-out every CAS-won terminal writer calls — flips them `woken` on SUCCESS and drops the entry on any other terminal, leaving the rows `pending` for the next start. The stash is process-local: a compose and a terminal on different uvicorn workers (a #1083 callback, a pull claim's result) miss it and the next start re-dispatches once — a duplicate turn, never a dropped wake. The framing lists the agent's own request ids + titles; an expiry carries the rider verbatim — "Denied by timeout; do not re-ask the same action without new information." — and the operator's reason is framed as data. A crash between the ending commit and the spawn loses the wake (accepted: the readback and the context line still carry it).

**The agent's read path.** `GET /api/agents/{name}/operator-queue/{request_id}` + MCP `get_my_ask` (see Endpoints), and an `Ended asks (last 24 h)` line in every platform-composed turn's Execution Context (`platform_prompt_service._resolve_ended_asks`: up to 5 request ids + disposition + time, platform alarms excluded, fail-soft). Pull-claimed turns go through the same `compose_system_prompt`, so they get the line too (the earlier note that the pull worker skipped the platform prompt, #1629, no longer holds). Since #3247 a `Pending asks` line sits beside it (`_resolve_pending_asks` / `_render_pending_asks`): `request_id (type, age)`, oldest first, at most `MAX_PENDING_ASKS` (8), then "and N more"; drawn from `_own_pending_conds`, the predicate that spends the open-ask budget, so the line and `queue_full` cannot disagree. No title on any turn: `triggered_by` does not say who reads the reply (`operator_response` resumes into the addressee's Workspace chat, a `schedule` can deliver to a Workspace seat, a delegated `agent` child reports into its parent's channel thread), so `list_pending_asks_for_agent` selects `request_id`, `type`, `raised_by` and `created_at` only and `get_my_ask` is where the agent reads a title. A row with no `raised_by` (pre-#611) is in the budget and so on the line, marked `not replaceable` — `_replace_target` refuses it with 422 `invalid_replaces`; the "replace it" hint is dropped when nothing listed is replaceable. An ending the agent authored reads `replaced` or `withdrawn` on the Ended asks line (`agent_ending_kind`, from the `replaced_by` the read selects — never the reason).

**An approval addressed to someone else (trinity-enterprise#980).** The queue lists an ask to anyone who can use its agent, but a platform-raised approval (`raised_by='gate'`, type `approval`) is ended only by the people in its `resolved_to` (`ask_service.may_end`; an admin may cancel, never approve). `ask_service.addressed_view(row, actor)` returns `{waiting_on, can_decide}` from that same predicate (None for every other row), and the operator's person view carries it as `addressed`. `QueueCard.vue` and `/m` (`utils/skillGateCard.js::addressedReadOnly` / `addressedWaitingOn`) then offer no controls and say "Waiting on <email>. Only they can decide this, from their Workspace Inbox." — instead of a refusal after the click. A skill gate's own card (`gate`) still wins where present. A `gate-addressee-only-` request id (`ADDRESSEE_ONLY_ID_PREFIXES`) is listed and opened only by the person it is addressed to (its `addressed_to_email` or one of its `resolved_to`, case-insensitive) and admins — never by anyone else who can use the agent, its owner included: an agent's project request names people and tasks of a project they may not be able to open, and the primary contact it is addressed to need not own the agent (trinity-enterprise#1089). Keyed on the addressee, not the owner, in all three places the owner-only rule applies (the SQL condition behind the list and its `total`, and `_hidden_from` for `GET /{item_id}` and `/agents/{agent_name}`); `workspace-problem-` stays owner-only. Tests: `tests/unit/test_ent980_addressee_only_gate_ask.py`, `queueCardAddressed.mount.spec.js`, `mobileAdminGateCard.mount.spec.js`.

**An answer to an ask addressed to a canon role (trinity-enterprise#1042).** An ask raised `to: role:<id>` (trinity-enterprise#1007) is delivered only to the people seated in that role, and its ANSWER is fenced to them too: `ask_service._seat_fenced(row)` is the one predicate `may_end` and `addressed_view` share — a gate approval (answer and cancel, as above), the answer to a row whose `to_role` parses as a role id, (trinity-enterprise#1053) the answer to a `to: approver` row with a non-empty snapshot, or (trinity-enterprise#1629) the answer to an agent's `to: primary` approval stamped with the seat that chose it — decided against the raise-time `resolved_to` snapshot, never a live lookup. That snapshot holds only the seated approvers who could open the agent at the raise (#4501): an `approver` ask nobody seated can open is refused `422 role_cannot_open_agent` and never filed. An empty or unreadable snapshot is nobody — except on an `approver` row, which is then not fenced at all: a legacy row from before the seat snapshot stays answerable by any person with access, as it was (a new `approver` ask cannot be empty — an unfilled seat is `role_unassigned`). An admin without the seat may cancel, never answer; cancel and bulk cancel are not narrowed for role-id, approver or primary asks; `viewer`, `operator`, and a `primary` ask that is not a stamped approval are unchanged. Every door inherits it: the Operations `/respond` route and the MCP `respond_to_operator_queue` tool over it refuse 403 `not_addressee`, and the Workspace answer keeps its own addressee 404 in front of the sink. `AskNotAddressee.role` carries the `role:<id>` (or `approver` / `primary`, via `_fenced_role_of`), and each catch site words the refusal by the role's label with a remedy ("This ask was addressed to the <label> role; only a person seated in it can decide it. Ask someone seated in that role to answer it from their Inbox, or have it cancelled so the agent can ask again."), never a person. The person view's `addressed` covers these rows as well, so the card goes read-only before the click; a fenced row with an empty snapshot reads `{waiting_on: [], can_decide: false}`. The Operations UI still shows its own fixed `not_addressee` text. Tests: `tests/unit/test_ent1042_role_answer_fence.py`, `tests/unit/test_ent1053_approver_answer_fence.py`.

**An approval addressed to the primary (trinity-enterprise#1629).** `primary` is the default `to` of an approval, and with no seat provider it resolves to the agent's owner — so the fence keys on how the audience was chosen, not on the snapshot. `role_addressing.Resolution.seated` is set only where the provider named people; `ask_service.raise_ask` (agent raise, type `approval`, `to: primary`) writes `_primary_stamp` — `primary` for seated people, `owner` for the owner standing in under `resolve_addressee` — into the decider-seat context key (`_WORKSPACE_DECIDER_SEAT_KEY`), after the agent-context strip. `_primary_seated(row)` (agent + approval + `to_role` primary + that stamp) joins `_seat_fenced`'s answer arm; it reads the stamp alone, so a stamped row whose snapshot was emptied waits on nobody rather than reopening. The stamp does not read reach: a primary who cannot open the agent still holds the fence, and the row waits on them while cancel, the agent's withdraw and an admin's re-address stay open, so nothing is left that nobody can end. An admin's re-address by rule returns the new stamp as `seat` (`primary`, `owner`, or `null` when the re-run left the row open). `readdress_role` and `admin_readdress` by rule re-stamp the row from the same fresh resolution (`_fresh_audience` returns the stamp; `None` removes it), and `_address_unchanged` already compares the stamp, so an answer from a card read before a primary-to-owner flip is `409 readdressed`. The refusal (`role_message`, role `primary`) names "the agent's primary" and never says "seated", since the owner may be the one it waits on; `detail.seat` is `primary` or `owner` and carries no person. No stamp — no provider, a provider with no answer, the operators, a legacy row — stays open; questions, alerts and cancel are untouched. Tests: `tests/unit/test_ent1629_primary_answer_fence.py`.

**Who an approval is filed for (trinity-enterprise#1630).** One reader, `role_addressing.resolve_decider(agent, role, *, owner_lookup, reach, approver_may_stand_in, asked)`, answers for asks (`ask_service._address`), skill gates (`skill_gate_service._decider`) and the optional module's workflow steps (`approver_may_stand_in=False`). Order: the seated primary who can open the agent; seated and none can → `RoleRefused role_cannot_open_agent`; nobody seated → the owner; else the seated approvers; else `role_unassigned` (`cause` `CAUSE_NO_PRIMARY`). `assignment_provider.read_role_people` returns one of `SEATS_ANSWERED`, `SEATS_NO_MODULE` (today's behaviour) and `SEATS_UNREADABLE` (→ `role_unavailable`, `cause` `CAUSE_UNCHECKED`; an ask answers it 503, as a gate does, while the same code at 422 means no roster here answers the role). **The marker:** an approver standing in is stamped `approver` in the decider-seat context key (`_WORKSPACE_DECIDER_SEAT_KEY`) on a row whose `to_role` stays `primary`; `ask_service.deciding_role_of(row)` is the one place that turns it into the deciding role, and the answer fence, `addressed_view` (`waiting_on_seat`) and `approver_run_service` read it there. Re-addressing a waiting row uses the split pair `who_is_seated` / `stand_in`, never the refusing reader: a refusal there would leave the removed person deciding. For an agent's own approval the approver stands in at a re-address only on a row already stamped `approver`; a gate card goes to exactly who a fresh request would reach, else to the person seated now, else to nobody (`skill_gate_service.waiting_audience`, and `ask_service.readdress_gate_cards` for cards put to `approver` or `role:<id>`). **Stated limit:** when a waiting approval loses everybody who could decide it, nobody is told. The card stays on the Operations page with "Nobody can answer this until a primary person is assigned.", the agent's Access tab says the same to the person who removed the seat, any person with access can cancel the card, and an admin can re-address or end it. Cards: `utils/skillGateCard.js::standInNote` and `waitsForNobody`. Tests: `tests/unit/test_ent1630_who_can_answer.py`, `tests/unit/test_ent1630_gates.py`.

**Withdrawing a pending ask (trinity-enterprise#901).** `withdraw_ask(request_id, reason)` (MCP, self-acting) → `POST /api/agents/{name}/operator-queue/{request_id}/withdraw` → `ask_service.withdraw`: the reason is whitespace-collapsed and bounded (1..500, else 422 `invalid_reason`); the lookup is scoped to `(agent_name, request_id)` and requires `raised_by == 'agent'` on the column (gate, platform, NULL-raiser and about-a-person rows are one uniform 404 `ask_not_found`); `db/operator_queue.py::withdraw_item` runs `_end_own_pending` — the replace's compare-and-set, `honour_deadline=False` — writing `cancelled` / `disposed_by='agent'` / `disposition_reason=<reason>` / `replaced_by=NULL`. A lost CAS returns the row as it stands: already withdrawn by this agent → 200 `replayed` (+`differs`), any other ending → 409 `ask_ended` (ids and enums). On a win: `ended_for` says whose turn ended it (trinity-enterprise#1632: `user:<id>`, `schedule:<id>`, `nobody`, or empty when not known, from `turn_tier_service.turn_author` over the turn header, which counts only while that turn is RUNNING on the agent; `replaces` records it too); the person view alone words it as `ended_turn {kind, name}`, and no machine view or Workspace payload carries it. One `withdrawn` audit row (agent-keyed, `has_reason` and `ended_for`), the agent-keyed `operator_queue_cancelled` trigger, the observers (no wake — `_wake_filer` skips agent endings). `ask_service.agent_ending_kind(row)` (`replaced` when `replaced_by` is set, else `withdrawn`) is the ONE derivation: the receipt, `get_my_ask`, the operator's person view and the Workspace projection carry it as `agent_ending`; the Workspace adds `ending_reason` for a withdraw only; a person whose answer loses the race reads "The agent just withdrew this ask". The Workspace learns of it on its next fetch (parity with a person's cancel).

**Replacing a pending ask (#3247).** `ask_operator(replaces=<request_id>)` — the agent's OWN pending ask, `raised_by == 'agent'` (a gate, platform or NULL-raiser row, or another agent's, is one uniform 422 `invalid_replaces`). `db/operator_queue.py::create_native_item(replaces=)` runs, under the per-agent lock in ONE transaction: the compare-and-set on the predecessor (`status='pending'`, the raiser belt, not past its deadline) → `status/disposition='cancelled'`, `disposed_by='agent'`, `disposed_by_email=NULL`, `disposition_reason='replaced'`, `replaced_by=<successor uuid>`; the depth count; the insert carrying `replaces=<predecessor uuid>`. A lost CAS or a colliding insert rolls the whole replace back. A person who answered first wins: 409 `replaces_ended` with ids and enums only (`replaces`, `ask_status`, `disposition`, `disposed_at`, `replaced_by`); a predecessor past its deadline is expired in that transaction (the EXPIRED event follows) and then refused. T8: an agent's `approval` whose non-empty canonical `proposal` equals one of the agent's own pending agent-raised approvals is 409 `already_pending {request_id}` unless `replaces` names that ask — checked inside the same locked transaction (`_pending_proposal_match`, after the CAS, before the count), never for a question, an alert, an empty proposal or a gate raise. The 409 `replaces_ended` carries `disposed_by` and its message is branched on it (a platform ending is not called an operator's). The replaced ask wakes nobody (`_wake_filer` skips an ending the agent authored). The receipt and `get_my_ask` carry `replaces` / `replaced_by` as request ids (`ask_service.request_id_of`); the machine listing copies the raw uuids. No queue-file syntax; a file-channel predecessor (`raised_by='agent'`, stamped at ingest) is replaceable natively and its entry flips to `cancelled` on the next write-back. **Surfaces** name the other ask by `request_id` in a badge ("Replaces …" / "Replaced by …") — there is no deep link to a single item. The Workspace projection (`client_portal/asks/service.py`) maps `disposed_by == 'agent'` to `ended_by: agent` before its email arm and names the other ask only when this ask's addressee could already see it (same agent, same addressee, a visible kind); otherwise the link is `None`.

**An alert raised again (trinity-enterprise#1367).** An `alert` that replaces the agent's own pending `alert` is the same condition raised again, and must not look new. `raise_ask` allows it (`carry_raise_history`, an agent's alert naming an alert) and `create_native_item` decides it on the rows its transaction holds, right after the replace's compare-and-set wins: `_raise_history` writes `first_raised_at` and `raise_count` on the successor in the same insert, so every rollback writes neither. A predecessor that already carries a count hands it over (+1); one that does not was raised before the columns existed, and the chain is counted there by walking `replaces` backwards on the same connection (this agent's alerts only, each link confirmed by its `replaced_by`, at most `_RAISE_CHAIN_WALK_MAX` = 100 links, a visited set against loops; no data migration). Only a parsed, ISO-Z date is ever copied. `created_at` stays this copy's own filing time (the Workspace's run provenance, the audit trail, `since` and retention read it as that).

- **Age.** `list_items` orders the pending section by `coalesce(first_raised_at, created_at)`, as do the store's `openItems`, the Workspace urgency order and the agent's own "Pending asks" line; `operator_queue_service/rows.py::_aged_at` starts the operator's aging bound there too, so a standing condition ages (`aging` / `aged_since`) however often it is raised again. The cursor walk and the Workspace Inbox's default order run NEWEST first and keep `created_at`, the latest raise, so the longest-standing condition is not buried; the small time label on a card is the latest raise as well.
- **A repeat does not notify again.** `ask_service._quiet_repeat(row, predecessor)`: the history was carried, the priority does not rank above the predecessor's (`platform_alerts.priority_rank`) and `_audience_of` matches on both rows (`to_role`, `addressed_to_email`, `resolved_to`, the room); in a room the title must be unchanged too, because the room's line quotes it. Then the raise sends no `operator_queue_new`, posts no "asked" line, and its `EndingEvent` carries `quiet=True`, which `shared_sessions.on_ask_ending` skips. The predecessor's `operator_queue_cancelled` trigger still goes out (it is what makes an open page swap the row) and both audit rows land (`raised` gains `raise_count` and `first_raised_at`). A higher priority, a different person or a different room announces exactly as any raise does, and still carries the history.
- **Shown.** `utils/operatorQueue.js::queueRaisedLine` → "raised N times · first raised 3d ago" on a pending row with `raise_count >= 2`, through the slot `queueSeenLine` already fills on `QueueCard`, `QueueItemDetail` and `/m`. A machine key reads both fields (`_MACHINE_ROW_FIELDS`); the agent's receipt and `get_my_ask` are unchanged.
- **Stated limits.** A file-channel alert has no `replaces`, so its repeats stay separate rows. A replaced question or approval keeps a new age. A raise after a person ended the alert starts a new count. A chain whose older links retention deleted, or longer than the cap, counts from the oldest link left. Each replaced copy stays in the Resolved feed as "Replaced by the agent".

**Person fields withheld from machines (trinity-enterprise#611, #715).** `GET /api/operator-queue`, `/{id}` and `/agents/{name}` give any non-person principal (agent, system, ops, connector, portal_delegate and whatever scope ships next) an ALLOWLIST projection, `routers/operator_queue.py::_MACHINE_ROW_FIELDS`: no `responded_by_id`, `responded_by_email`, `addressed_to_email` (a file entry's too: the agent wrote it, but the same key reads its siblings' rows), `disposed_by_email` or `resolved_to`. A column added later stays out until someone classifies it. The platform's heads-ups ABOUT a person (`operator_queue_service.is_about_a_person`: the ent#499 problem report and the ent#308 inbox collision, both reserved prefixes) are not returned to a machine at all: excluded in SQL before the limit on both list routes (trinity-enterprise#815 — dropped after it, they could empty a machine's page; the SQL match equals the Python rule exactly on SQLite and on a UTF-8 PostgreSQL database with a non-Turkic collation, and the Python rule stays as a belt; a belt drop — e.g. a legacy upper-case row under a Turkic collation, where `lower('I')` is `ı` — nulls the broad list's `total` with a warning), 404 on the item route. The agent's own readback (`get_my_ask`) answers one exactly like an unknown id, 404 `Ask not found` (since trinity-enterprise#751; pinned by trinity-enterprise#780, which drives every handler of the queue's routers with a real agent key and the real system key over the real emitters' rows, and keeps two censuses in `tests/unit/test_ent715_queue_person_fields.py`: every handler placed and every door that returns rows consulting the one predicate, and every read of a queue row in the backend classified, its ending observers included). A person is `is_person_principal`: a JWT session or the person's own user-scoped key, so a machine that holds a user-scoped key (an ops dashboard) passes by design. That is the queue's rule. `routers/reports.py` withholds a report's audience from EVERY key, the person's own included (`is_interactive_principal`), because it governs what an MCP tool result may carry; the queue withholds a person's identity from machines, and a person's own key is a person reading their queue. Which agents' rows a machine reads is its reach (`_accessible_set`): an agent key reads only its own reach (trinity-enterprise#629, trinity-enterprise#872), and an admin-owned system key the whole fleet, in the projection above. **`execution_id` and `continues_execution_id` by tier (trinity-enterprise#1863):** for a caller at the share tier of the item's agent (`agent_viewer_tier`: a person it is shared with, an agent key in a shared person's turn or on an agent its owner does not own) `_without_run_ids` answers `execution_id: null` and leaves the keys `execution_id` and `continues_execution_id` out of `context`, on the three reads and on the row `respond` and `cancel` return.

**Surfaces.** ONE rule, `utils/operatorQueue.js::queueEnding(item) → {kind, label, who, when} | null` (+ `queueEndingText`, `queueEndingSortTime`, `recentlyEnded`): ResolvedCard shows who and when (relative, absolute on hover) and the cancel reason; the resolved feed and the list API order ended rows by ending time (#627 AC6); `/m` gets a "Recently ended" strip from the fetch it already made; the Workspace (`include_ended`, read past the operator's Clear All) lists asks that ended in the last 7 days on the agent page and in chat with a coarse who (`you` / `the operator` / `timeout`) — never an operator email or the reason — with no answer controls, while the sidebar count, the "N asks waiting on you" line (Work, Info) and a project's Needs you (pending list rows — an ask the person opened stays drawn until collapsed, #3574) stay pending-only — and a chat's ended chat-turn asks stay as its history rows through the chat's own read (`?chat_id=`, ent#610 PR A2); an answered ask stays listed as the server's `answered` projection. The wake opt-in copy (ReliabilityPanel) and the Clear-All confirmation say only what the platform delivers.

**Guards.** `test_ent329_operator_resume.py` G2 re-pinned to the sink: both spawners' only call site is `services/ask_service.py` (separate floors), every function feeding `_ended(` must refuse on `_status_conflict` in an `if` or take its rows from a named set-CAS accessor, and only `_ended` iterates the observers. The #2376 writer guard names the sink as the one writer. The route-level test (pending A + already-cancelled B ⇒ the wake gets only A) and three call-site mutations are in `tests/unit/test_ent611_ask_endings.py`.

**Residuals.** Since trinity-enterprise#886 the answer and ending wakes carry no `source_user_email`. Rows written before it keep the stored value, and nothing re-renders them into a prompt. An undiscussed resume on a gated agent keys its gate requester as `trigger:operator_response`, so its caps pool across responders. Accepted wake loss on a crash; no native path for ephemeral agents; the pull path lacks the context line.

### Raising an ask (trinity-enterprise#611, PR B)

**Why.** Before PR B an agent asked a person by appending to its own `~/.trinity/operator-queue.json` and waiting up to 5 s for the poller: nothing was validated at the call (a malformed entry was clamped or quarantined out of sight), there was no receipt, and nothing answered "did my ask land?". The native path validates at the call, stores, announces and answers with a receipt.

**Entry.** `POST /api/agents/{name}/operator-queue` (`agent_router`, `raise_my_ask`) and the MCP tool `ask_operator` (`src/mcp-server/src/tools/operator_queue.ts`). Self-acting like the readback: `get_self_acting_agent` (agent key == name, system key == `trinity-system`, anything else → 403 `agent_identity_required`); the MCP tool takes the agent from the key and forwards only the schema's declared fields. Ephemeral agents stay fenced (no `_EPHEMERAL_ALLOWED_ROUTES` change) and keep the file. Body `OperatorAskCreate` (`extra="forbid"`): `request_id`, `title`, optional `question`, `type` (approval · question · alert), `priority`, `options`, `context`, `proposal`, `to` (primary · approver · viewer · operator), `expires_at`, `supersedes_expired`.

**The sink entry** — `ask_service.raise_ask(agent_name, ask, *, raised_by, channel, actor_user)`, the seam the gate path (trinity-enterprise#164) calls with `raised_by="gate"`, `channel="gate"` and a `gate-` id. An unknown `raised_by` (`ASK_RAISERS`) or `channel` (`ASK_CHANNELS`), or a channel that does not go with the raiser (`gate` if and only if `raised_by="gate"`), is a `ValueError`, a programming error:
1. **Static validation** (`_validated_ask`), every refusal a named 422: `invalid_ask`, `invalid_request_id`, `reserved_request_id`, `invalid_type`, `invalid_priority`, `invalid_title`, `field_too_large` (`field`, `limit`, `unit`), `invalid_question`, `invalid_options`, `options_required`, `invalid_context`, `invalid_proposal`, `invalid_to`, `invalid_expires_at`, `invalid_supersedes_expired`. Sizes are measured by the ingest clamp's own `_json_bytes`; the agent never authors the Workspace thread (`workspace_session_id` is platform-written). The id namespace depends on the raiser: an agent's `request_id` may not use a platform-reserved prefix (`reserved_request_id`, `gate-` included); a gate raise's must start with `gate-` (`invalid_request_id`).
   **Atomic-ask caps (#3243)**, right after the replay and before the rate caps (`_refuse_over_caps`): `too_many_options`, `option_too_long`, `invalid_options` for a chip lookalike, and `title_too_long` on an agent's raise — see [security.md §26](../requirements/security.md). The file sync holds the same NEW entries (`invalid_options` / `invalid_title` id lists on `platform.ingestion`, not counted in `held`).
2. **Replay.** The same `request_id` returns the first receipt (`status: replayed`, HTTP 200) with `differs` naming each field that is not the same. It runs before every time-dependent check, so a retry after the clock moved past the deadline floor still gets its receipt. Never across raisers (`_replay`): a gate raise whose id names a row the gate did not raise (a file row named `gate-…` from before the reservation) is 409 `request_id_taken`, at both replay sites.
3. **Rate caps.** The #1632 buckets (`operator_queue_create:{agent}` and `_fleet`) → 429 `rate_limited`. Right after the replay and before every check that reads the database, so a refused ask spends a token and the re-ask scan (up to 200 stored proposals) cannot be repeated for free; a replay spends none. A gate raise neither spends nor is refused by the agent's buckets, and gate rows are not counted in its depth cap — the gate caps its own raises (trinity-enterprise#751, [skill-gate.md](skill-gate.md)).
4. **Deadline floor (C5).** `expires_at` needs a timezone and must be at least 15 minutes out: the bound on the expiry wake's agent-driven self-trigger.
5. **The re-ask link.** `supersedes_expired` must name the agent's OWN expired ask, raised by the same raiser (`_raiser_of`: the column, else the agent's own for a row older than it, nobody's for a platform alarm; one uniform 422 otherwise). C6: repeating one of the same raiser's expired `proposal`s without the link is 422 `reask_requires_link` (with `expired_request_id`); the scan filters on `raised_by`, so an agent's denial never blocks the gate, nor the reverse.
6. **Addressing.** A registered provider answers first (`assignment_provider.people_for`, optional); its empty answer means nobody fills the role, and a `primary` ask then goes to the owner — `role_addressing.resolve_addressee`, the one owner stand-in shared by asks, proposals, messages and voice (trinity-enterprise#1134; the skill gate keeps `resolve`, which still says nobody fills it, so an owner never self-approves a gated run). With no provider, `primary` → the owner's email (and so the owner's Workspace), `operator` → no person. An owner without an email (or no owner) makes it an operator ask with `resolved: false`; raised during a Workspace chat turn, the chat shows a content-free line where it was asked (kind, *went to the operators*, why, the Access-tab remedy — never the ask's title or question), drawn from rows marked `notice: true` in that chat's `chat_id` read (`portalChatAsks.chatTurnNotices` / `askNoticeLine`); an explicit `to: operator` shows none. `to: project` (trinity-enterprise#1134) is resolved by a registered target resolver (`role_addressing.register_target_resolver`, registered by the projects module): from the turn's own chat or room only, to ONE person — the steward, else the creator — answerable only by them (`_seat_fenced`); 422 `project_unavailable` (no resolver) / `not_in_project_turn` / `project_unreachable`, nothing filed; the card says *To you as this project's steward|creator* from `WorkspaceAsk.destination`; `approver` / `viewer` → 422 `role_unassigned` until someone fills them. Several people are recorded in `resolved_to` and none becomes the single Workspace addressee: the ONE ask is delivered to each of them on read (trinity-enterprise#816, the 2026-10-07 ruling — no duplicate rows). The Workspace list matches `addressed_to_email = viewer` OR `viewer ∈ resolved_to` in SQL (`db/operator_queue._resolved_to_contains`, a JSON-quoted, LIKE-escaped, case-insensitive membership check that runs unchanged on SQLite and PostgreSQL), and every per-ask door (`client_portal/asks/service._is_addressed_to`) applies the same rule, so a non-addressee still gets the uniform 404 (Invariant #8). The first answer wins through the sink's compare-and-set (a later answer is `already_resolved`); the others read `ended_by = someone_else` with `answered_by` (that co-addressee's account name, else address — an operator's ending stays the unnamed `operator`). Dismiss and Discuss are refused on a shared ask (422 `shared_ask`, hidden in the card) until they are per person. `resolved: true` therefore means a person's Workspace shows the ask. Reports and messages keep refusing a multi-person role (`role_resolves_to_several`) — they have one reader.
7. **Atomic create** (`db/operator_queue.py::create_native_item`): replay check, pending count and insert under ONE per-agent lock (PostgreSQL `pg_advisory_xact_lock` keyed on the agent, SQLite `BEGIN IMMEDIATE`) → 429 `queue_full` at the depth cap. A lost race comes back as a replay of the row that won: a concurrent native retry waits on the lock, and a file entry re-using the id that lands between the replay check and the insert (the poller does not take the lock) meets the insert's `ON CONFLICT DO NOTHING`.
8. **Side effects.** One `raised` audit row (ids and enums only; `source` api or system), attributed to the AGENT (`actor_type` agent — never the owner its key resolves to) with the presented key and the owner's email carried explicitly (the ent#614 rule), and a thin `operator_queue_new` `{id, agent_name}` spawned on the loop (the store refetches).

**The row.** `channel=mcp` and `raised_by=agent` (a gate's: `gate` and `gate`; a `gate-` row is platform-minted, so the ent#329 wakes skip it and the gate resumes its own call), `to_role`, `resolved_to`, `proposal`, `supersedes_expired` (the predecessor's uuid), `delivery_state=not_applicable` / `delivery_detail=mcp_raised`. It sits outside the file contract everywhere (`_file_contract()` = `channel` NULL or `file`): the sync index lists its id as `foreign`, the responded and terminal write-backs and both sweeps never touch it, and Clear All hides it once answered, since there is nothing left to deliver.

**The receipt.** `status`, `id`, `request_id`, `raised_by`, `channel`, `type`, `to_role`, `resolved`, `ask_status`, `disposition`, `disposed_at`, `expires_at`, `wakes_on_ending` (true unless the owner switched the wake off; always false on a platform-minted row, which the wakes skip), `wake_state` (abilityai/trinity-enterprise#1108 AC #4: `pending` = answered but the agent was not running, `woken` = a turn carried it, null = no wake owed yet), `supersedes_expired` (the predecessor's `request_id`; `get_my_ask` names it the same way), plus `differs` on a replay, and `approval_run` (`approver` | `limited` | null) with `approval_run_reason` (trinity-enterprise#1437: whether an answer can run the proposal with owner-level access). It names the ROLE, never an email — and so do the reads: `addressed_to_email` is withheld from every non-person principal, like `resolved_to` (on every row since trinity-enterprise#715).

**The file channel.** Kept for two releases. The poller skips a file entry re-using a native id before any branch reads it (logged once per agent and id), creates through `create_operator_queue_item_with_outcome` and never counts, announces or audits a row it did not insert, and logs the file channel's deprecation (naming `ask_operator`) on the first ingest per agent per process. A new `type: "credential"` entry is addressed by the reader chain of the native raise (`role_addressing.resolve_credential_reader`, #4599): the platform picks the reader, the entry's `addressed_to_email` is ignored, and the entry runs the kind's own raise checks (name policy, no options, the destination validated and stored in its normalised form, context size) through `filechannel.CredentialCycle`. The chain is resolved once per agent per sync cycle and at most 10 destination checks run per cycle. An entry that cannot be filed is held, not ingested: no row, the entry stays `pending`, and its id is listed in `platform.ingestion` under `role_cannot_open_agent` (nobody who could fill it can open the agent in their Workspace), `no_person` (nobody resolved, or several) or `invalid_credential` (the entry fails the kind's checks). A lookup that failed holds the entry for the cycle with no marker, and it is read again on the next cycle. Limits: a file row carries no role, so it does not follow a later seat change and an admin cannot re-address it by rule; an unaddressed credential row ingested before #4599 stays as it is (cancel it); the native route's check of the agent's own `key_env` value is not run for a file entry (delivery checks it).

**Surfaces.** `utils/operatorQueue.js::queueReaskBadges`: a re-ask names the expired ask it re-raises ("Re-ask of …") and the expired ask names its successor ("Re-asked as …"), on QueueCard and ResolvedCard; a re-ask whose predecessor is not loaded still says it is one. `components/operator/QueueProposal.vue` (rows from `utils/operatorQueue.js::proposalRows`) shows the `proposal` read-only and expanded on every card that offers the decision: the open QueueCard (never behind "Show details", unlike `context`), the `/m` ops card and the Workspace ask (`WorkspaceAsk.proposal`). ResolvedCard keeps it too, so the record says what was decided. Agent-authored, so text only, never `v-html`. A native row carries no sync badge (there is no file to be out of sync with), and the Workspace reads it as `confirmed`.

**Guards.** G3 (`test_1677_operator_alert_emitters.py`) allowlists `raise_ask` and the two new facade methods with a justification; `test_1402_prompt_contract.py` pins that the prompt teaches `ask_operator` by its bare name before the file.

### Which chat an addressed ask attaches to (trinity-enterprise#734)

**Why.** Every addressed ask was filed under the pair's Main chat (ent#429/#523), because nothing at raise time knew which execution raised it. The ent#610 amendment (2026-09-30) splits asks in two: one raised during a chat turn belongs to that chat; one raised by a background process (schedule, loop, gate) renders in no chat and keeps `chat_id = Main` only as the reply target. **Exception (ent#1171):** an ask raised during a reminder-wake turn — where the reminder was set in the addressee's own session — is treated the same as a chat-turn ask in Main: `raised_in_turn = true`, the ask renders as a tile in that addressee's Main conversation. Reminder wakes not bound to the addressee's session, and all other background processes, keep the reply-target-only behavior.

**Flow.** MCP `ask_operator` → `POST /api/agents/{name}/operator-queue` (`raise_my_ask`) → `ask_service.raise_ask(…, platform_execution_id=X-Trinity-Execution-Id)` → `_platform_turn` (this agent's own execution, else None) → `operator_queue_service._workspace_attachment(agent, addressee, execution_id=turn)` (returns `(chat, raised_in_turn)`; the turn is passed for `raised_by="agent"` only) → `client_portal.service.chat_for_execution(agent, addressee, turn)`, which reads the execution row and returns its `source_channel_chat_id` iff the row is still `running`, `triggered_by == "public"`, `source_channel == "portal"`, `source_channel_client` equals the addressee, and `get_portal_session(chat, agent, addressee)` finds the session (an archived, i.e. reset, Main counts: it stays listed and resumable, and Reset is refused mid-turn). The running check bounds a forged header (the agent process can send any of its own execution ids): at most another live turn for the same addressee. Otherwise, or on any exception (a warning, never a refusal), `ensure_thread_for_ask` → Main. The chat is written as `context.workspace_session_id` and, only when the turn's chat matched, `context.workspace_raised_in_turn = true`; `client_portal/asks/service.py::_project` exposes them as `chat_id` and `raised_in_turn`. The second fact is what separates a chat-turn ask raised IN Main (a tile there) from a pure background ask whose `chat_id` is Main only as the reply target (no tile anywhere); see the ent#1171 exception in **Why** above for reminder-wake asks. Both keys are `_PLATFORM_CONTEXT_KEYS`: stripped from agent content at both boundaries, and ignored by the replay `differs` and the #2915 file-sync comparison.

**The link already existed.** Nothing new is written at dispatch: both portal turn-creation sites (`start_portal_turn`, `_precreate_sync_execution`, plus `portal_chat`'s own `execute_task` for the cold retry) stamp `source_channel_chat_id` / `source_channel_client` at creation (ent#457/#2426), so no column is added. `triggered_by` is checked as well as the channel because `schedule_workspace_delivery` stamps the same portal destination on a schedule row; a delegated child inherits the stamp (ent#265) under its own trigger.

**Unchanged.** The file path: `_clamp_ingested_item` calls `_workspace_thread_for` (the no-turn view of `_workspace_attachment`) — the file carries only what the agent wrote — so a file ask stays on Main. The ent#429 strip runs on both paths before the platform value is written.

**Tests.** `tests/unit/test_ent734_ask_raising_chat.py` — chat turn → that chat; schedule / loop / agent / mcp / room / gate / no / unknown / foreign / finished execution → Main; a running turn in an archived (reset, resumed) Main → that chat; the addressee match ignores email case; another addressee's chat and a session of another pair → Main; a `public` row under a non-portal channel → Main; an agent-planted `workspace_session_id` and an agent-cited `context.execution_id` never win; a lookup failure → Main + a warning; `raised_in_turn` true for a turn in Main, false for a schedule there, an agent-planted flag stripped on both paths and never read as a rewrite, only a literal `true` projects.

### An ask raised in a room comes back to that room (abilityai/trinity-enterprise#1135)

**Raise.** `raise_ask` → `_raising_room(agent, turn, type)` → `shared_sessions.service.room_for_execution` (the execution must be this agent's, RUNNING, `triggered_by="room"`, `source_channel="room"`; the agent a current participant of an open, unexpired room) → `context.workspace_room_id` (a `_PLATFORM_CONTEXT_KEYS` member, stripped from agent input) beside the unchanged Main attachment → after the create, `post_ask_raised_line` ("`<agent>` asked: “`<title>`” — waiting on `<who>`."). Agent raises only; never a gate or credential ask; fail-soft.

**End.** `ask_service._ended` → observers: `shared_sessions.service.on_ask_ending` (one line per room/agent/event, every disposition — answered / cancelled / dismissed / expired / replaced / withdrawn) and `_wake_filer` (stamps `wake_state='owed'`, then spawns) → `operator_resume_service.maybe_dispatch_resume` / `maybe_dispatch_ending` → `_return_to_room` → `return_ask_to_room(room, agent, ask_block=_framed_message(…, to_room=True))`: open? seated? `_budget_exceeded_reason`? the agent's own wake cap? → `_wake_agent(Waker(kind="ask"), …, ask_block)` → `_wake_agent_locked` (runs on an empty delta) → `dispatch_and_await_terminal(triggered_by="room", source_channel="room", …)` → reply posted as the agent, cursor advanced, mentions cascade under the moderator's reach. `RETURN_DECLINED` → one clause in the room + today's `operator_response` / `operator_ending` dispatch; `RETURN_HELD` (skill gate) → `woken`, no ordinary wake; `RETURN_RAISED` (the room dispatch raised — a turn may have started) → the dispatch-error rule: claim released, `pending`, no ordinary wake. A spent wake cap posts its own line plus the "continues outside the room" clause. Endings take the room turn only when every ask of the event sits in one room and it is not a sweep.

**Restart.** `owed` → `woken` on a turn, `pending` when none ran (endings too). `list_pending_wakes_for_agent` = `pending|owed` over answered/cancelled/dismissed; the agent-start hook and, once per process, the poller's leader cycle after startup recovery (`redispatch_pending_wakes_after_boot`, reclaiming in-flight claims taken before the backend booted — `_backend_booted_at`, so a long-lived worker that gains the lease never takes back a live wake — and taking only endings from before the boot) re-offer them.

**Tests.** `tests/unit/test_ent1135_ask_room_attachment.py`, `test_ent1135_ask_room_return.py`, `test_ent1135_wake_restart_survival.py`.

### Discuss and Dismiss (trinity-enterprise#747, #748)

**Why.** A Workspace ask could only be closed in one go: pick an option, or type one answer. The person could neither ask the agent "why?" first nor say "this needs no decision" — a forced answer misleads the agent, and waiting for expiry is "a decision nobody made" (ent#627).

**Dismiss** (`POST /api/enterprise/client-portal/asks/{id}/dismiss`, `dismiss_ask`). The person gate (`PortalPrincipal.is_person`, 403 before the row is read) and the addressee's uniform 404 (`_owned_ask`), as the answer route; rate-limited `portal_ask_dismiss:{email}` 60/min. `ask_service.dismiss` is the sink's fifth ending: `cancel_item(disposition='dismissed')`, one `dismissed` audit row, the agent-keyed `operator_queue_cancelled` trigger, then the observers — so `_wake_filer` wakes an opted-in filer through `spawn_ending_dispatch(disposition='dismissed')`, whose framing says the person chose not to answer and not to re-raise the same ask straight away. An ask that already ended — or ends first in the race — is returned as it stands with a 200: no-op, not an error. The Workspace projection reads `status: dismissed`, `ended_by: you`; the agent's readback (`get_my_ask`) reads `disposition: dismissed` with an empty `response`; `ENDING_LABELS.dismissed` renders it on every surface ("Dismissed by you"). Client: `store.dismissAsk` marks the row dismissed at once (one list ⇒ it leaves the Inbox, the chat and the counts together) and posts only when `ASK_DISMISS_UNDO_MS` (5 s) lapses; the card keeps an inline Undo meanwhile (a chat tile stays a card, a pending-only surface keeps it drawn), a poll inside the window cannot resurrect it, sign-out drops it unsent, and a refusal puts the ask back with the server's reason. No confirmation and no reason field, by design.

**Discuss** (`POST …/asks/{id}/discuss`, `discuss_ask`, 30/min). Same gates. Not for an `alert` (422 `not_discussable`). One chat per ask: `db.set_operator_queue_discussion_link` writes `context.workspace_discussion_id` by a compare-and-set on the stored context text plus `status='pending'`, so racing clicks agree on one chat and an ended ask never gets one (409 `already_resolved`); the chat row is then ensured under that id (`create_portal_session`, `rename_portal_session` so its title — the ask's — is a person's and the generated title stands down, a `system` opening line, `touch_portal_session(added=1)`), which also heals a link whose chat insert failed. A second call — on a pending or ended ask — continues the same chat (`created: false`). The key is a third `_PLATFORM_CONTEXT_KEYS` member, separate from the ent#734 pair on purpose: discussing an ask moves neither where it was raised nor a background ask's reply target, and an agent cannot plant it. The projection carries it as `discussion_chat_id`; `list_asks_page(chat_id=)` adds the ask a chat discusses (`_discussed_in`, first page only), and `portalChatAsks.chatTurnAsks` draws it there — heading the thread and kept through truncated history (`placeAsksInThread(…, { sessionId })`). Discuss/Continue discussion is hidden inside that chat. Every turn there carries the ask through the OSS turn-context provider `asks.service._discussion_turn_line` (request id, kind, live status, options, and for an agent-raised ask its bounded body and proposal; "decide on the ask itself"). The decision stays on the one ask row: its card, or — for a waiting question — the composer's **Send as answer**, which posts the typed text as `response` (#2375). An approval is decided by its options (#2376); free text there is a note.

**The result comes back to the chat.** An answer that wakes an opted-in agent (ent#329/#430) used to leave the woken run's output in the execution history only: the person saw the agent start and never saw what it did. `operator_resume_service._workspace_destination` now stamps the run with the Workspace destination — `source_channel='portal'`, the ask's **discussion** chat only, `source_channel_client` = the addressee — only when the person who answered IS the addressee, a discussion was opened, and that chat is a live session of the (agent, person) pair; otherwise none (today's behaviour). The chat an ask is merely attached to (the raising turn's chat, or Main for a background ask) is deliberately NOT a destination (#3181 review F1): the stamp widens the run's audience — its final reply is posted verbatim to the person, a shared file reaches their Files tab (`turn_audience`), delegated children inherit the chat — so it is reserved for a person who opened a discussion. An undiscussed answer's run stays owner-only, with the operator-response framing. The ent#457 completion report then posts the result into that chat as an agent message (`source = completion:done|failed`), once, through its own recipient check; `operator_response` is not an inline trigger, so the no-double-post rule lets it through. The open chat catches up on the 20 s thread refresh (trinity#3439), and `store.answerAsk` records `askResultWatch` when the answer reports `resume_requested` so that chat (if on screen) re-reads its newest rows every 5 s for up to 5 min instead — a faster cadence over the same `reconcileTail`, stopping once the report lands; elsewhere the 20 s thread refresh (ent#557) badges it. A dismissal's wake stays undelivered: it acknowledges, it does not produce.

**Tests.** `tests/unit/test_ent747_748_ask_discuss_dismiss.py` (SQLite: ledger, wake once, races, uniform 404, platform-key strip, chat listing, turn line, route gates); `tests/unit/test_ent747_748_ask_writers_pg.py` (`requires_postgres`: the two CAS writers and the chat prefilter on both backends); `src/frontend/tests/unit/portalAskDiscussDismiss.mount.spec.js`.

### Ingestion caps (#1632)

The agent-authored sync boundary is the only untrusted operator-queue producer (there is **no HTTP create** — agent items flow through `db.create_operator_queue_item` from `_sync_agent`, and platform callers report through `platform_alerts.observe` (its `db.create_platform_operator_queue_item`), bypassing `_sync_agent`; since #1677 that exemption is split into platform-only kinds, which carry no budget, and agent-influenceable ones, which are budgeted — see "Platform exemption & emitter budget" below). #1402 makes this queue the approval channel for irreversible actions, so a compromised / prompt-injected agent flooding plausible "approve this" items causes operator fatigue → reflexive approval. The bound must stop a **hostile** agent (a rate-aware attacker), not just a runaway. All limits are env-tunable and generous by design (requirements §26.7).

Two independent bounds plus field hygiene, applied in-order per new `pending` request:

1. **DEPTH cap (primary, DB-measured ⇒ Redis-independent).** `pending = db.count_operator_queue_pending_for_agent(agent)` is computed once per cycle; a new item is admitted only while `pending + admitted < OPERATOR_QUEUE_MAX_PENDING_PER_AGENT` (25). At the cap the scan **stops** (`break`) — it does not keep dripping a growing file (that would re-scan on every 5s cycle → per-cycle DoS). Because it is DB-measured it holds through a Redis outage, which is why fail-open on the rate limiters is safe. Depth is the fatigue metric: a rate-aware drip that never trips the rate limit still can't accumulate more than 25 pending items.
2. **RATE cap (burst smoothing, Redis, fail-open).** Per-agent `rate_limiter.check("operator_queue_create:{agent}", 60, 60)` + fleet `check("operator_queue_create:_fleet", 300, 60)`, charged only at the real create point. Denied → the item is **held** this cycle and the scan `break`s (the window is monotonic within a cycle). The fleet cap bounds a colluding / shared-upstream-injected fleet in aggregate.
3. **Field hygiene** (`_clamp_ingested_item`, a total helper run **inside** the #1525 create try/except so any failure is quarantined, never hot-looped): `title`→300 / `question`→4000 / `type`→64 (#3385) chars **truncate-with-marker** (losing a real approval is worse than a clamped one; since #3243 a new agent entry with a title over 120 — `OPERATOR_QUEUE_ASK_TITLE_MAX_CHARS` — is held as `invalid_title` before this clamp, so the 300 truncation is reached only with that knob raised above 300); `context` serialized >8 KiB or non-serializable → `{"_truncated":true,"_original_bytes":N,"execution_id":<validated ≤128 & id-shaped, else null>}` (so a huge `execution_id` can't smuggle past the context cap); non-dict `context` → `{}`; `options` >4 KiB → a small dropped-marker list; `priority` validate-only (unknown → `medium`, legit `critical` untouched — the depth cap already bounds critical *volume*); **`created_at` normalized to ingest time** (an agent-supplied future date would pin the item atop the `created_at DESC` sort). `expires_at` is honored as authored.
4. **Reserved-id guard + malformed-id reject.** An agent item whose `id` starts with a platform-reserved prefix (`queue-flood-`, `poison-`, `cb-dormant-`, `sync-failing-`, `git-bloat-`, `skill-not-found-`, `val_`, `system-seed-`, `base-image-stale-`, `alert-budget-` (#1677), `sub-headroom-` (ent#434), `skills-legacy-adoption-` (#2744), `portal-inbox-collision-` (trinity-enterprise#715)) is **rejected** so an agent can't pre-create — and via `create_item`'s `on_conflict_do_nothing` silence — its own flood alarm or the #1402 poison alert. An `id` >256 chars or not matching `^[A-Za-z0-9._:-]+$` is rejected (a create PK can't be safely rewritten).
5. **Flood alert.** A depth-held / rate-skipped / malformed-id / oversize-file episode reports **one** condition per over-cap **episode** through `platform_alerts.observe` (kind `queue_flood`, subject `queue_flood:<reason>`; #3130: edge-triggered — a second alert needs the condition to have cleared; the 300 s cooldown is only the minimum spacing between episodes, stamped before an episode's first reading only; while an episode lasts it is re-read at most every 6 h (`OPERATOR_QUEUE_FLOOD_REREAD_SECONDS`); each reading carries the episode's start (`episode_started_at`, a material key), so after a person acknowledges, re-reads of that episode are snoozed for the snooze window and a new episode files at once, while a leader failover or restart loses the in-memory episode and a persisting flood may file once more; and `_end_flood_episode` ends it as the platform when the episode ends, #3254), budgeted as type `queue_flood` (#1677 backstop: ≤5 pending per agent), un-guessable id, priority `high`, wrapped so an emit failure never kills the sync. Platform-minted rows do **not** count toward the agent's own depth (file seam and native `queue_full` read one predicate, `_own_pending_conds`, with `_RESERVED_ID_PREFIXES` excluded) — before #3130 the alert counted toward the depth it reported and was re-minted every cooldown window (386 of one agent's 435 rows). A held file is told so: a file-level `platform.ingestion` block (`reason` ∈ `queue_full`/`rate_limited`/`invalid_id`/`invalid_options`/`invalid_title`/`role_cannot_open_agent`/`no_person`/`invalid_credential`, `max_pending`, `since`; since #3243 an entry over the authoring caps is held with its id listed — ≤10 — under `invalid_options` / `invalid_title` beside `max_options` / `max_option_chars` / `max_title_chars`, whatever `reason` wins; a held `credential` entry's id rides the same way under its hold's name, ranked lowest like the authoring caps and not counted toward the flood alert, #4599) rides the guarded write-back, written only when it changes and removed once nothing is held; a refused write is retried only after the file changes. The pre-#3130 backlog is collapsed once by the `supersede_queue_flood_backlog` migration (both tracks): newest pending flood row per agent kept, the rest `cancelled`, `disposed_by = 'platform'`, reason `superseded`. The single leader ⇒ no WS double-broadcast.

**Deferred/held semantics.** Held items are **not dropped** — they stay `pending` in the agent's file and are re-evaluated on a later cycle once depth/rate frees up (or after the operator resolves existing items). This is a behavior change agents must understand: an agent-supplied `created_at` is ignored, and a burst beyond the caps is throttled rather than fully ingested at once.

**Generous DB-sink belt.** `create_item` independently rejects (`ValueError`) `title`>4 KiB / `question`>16 KiB / `type`>1 KiB / serialized `context`>64 KiB / `id`>512 — an order of magnitude above the service caps so a clamped agent item or a small platform item never trips it, but the "platform bypasses the boundary" exemption stops being *solely* load-bearing (#1525's validate-at-boundary-AND-at-sink).

**Platform exemption & emitter budget (#1677).** Platform callers report through `platform_alerts.observe` (every in-repo platform emitter since #3254; the seam writes through `db.create_platform_operator_queue_item`), bypassing `_sync_agent` and therefore every file-seam cap — but the exemption is **split by influence, not by caller location**. A *platform-only* emitter — volume bound by platform cadence (edge-triggered, idempotent/bucketed id, leader-locked, or operator-driven): lease-reaper poison-park #1402, `agent_client` circuit-breaker-dormant, `sync_health_service` git-sync/bloat, the skills / system-seed / base-image / retention-guard / portal-inbox alarms (of which `skill_service._record_adoption_failure` carries its bound **per branch** since #2744: the terminal *"this install already has sources"* refusal is `low` with an idempotent URL-keyed id (`skills-legacy-adoption-refused-{sha256(url)[:12]}`, family prefix reserved) ⇒ **≤1 row per refused URL** with an operator's dismissal sticking, while its two genuine failure branches stay `high` and timestamped by product decision. That bound is **not** the "operator-driven" disjunct of the list above — its `_ALLOWED_CALLERS` entry claimed "admin-driven sync cadence" until #2744, and that was false: ent#236's auto-sync drives the same `sync_library()` unattended on a 300s-86400s timer, so what makes it platform-only is that its ONLY input is `skills_library_url`, which `routers/settings.py` blocks on the generic settings PUT (`LEGACY_SKILLS_LIBRARY_KEYS`, 422) and no other writer reaches), `schedule_tier_alerts.sync` (#4281 — one row per agent × creator whose enabled schedules run as a shared person; the row count is bounded by the agent's share list, which only the owner changes, and the reading is decided from the creator's live schedules on every call), `subscription_headroom_alerts._emit` (ent#434 — edge-triggered per weekly window via a deterministic reset-day id whose on-conflict makes a re-emit a no-op, plus a per-cycle cap; no agent input reaches any field), and `validation_service._notify_operator_on_failure` (**converted to a direct DB create in #1632**, which also fixed a latent bug where it appended to a bare list the sync loop can't parse) — carries no budget and stays unthrottled. An *agent-influenceable* emitter — one whose VOLUME an agent can drive: `task_execution_service._alert_skill_not_found` (#1410: one `priority:"high"` item + notification per **distinct** unknown slash-command, at $0/turn — the per-command dedup and timestamped id never collapse distinct commands) and `git_service._emit_gitignore_untracked_alert` (#2529: the per-Push `.gitignore` sweep names what it untracked **and what it newly un-ignored** — the gate is `GitignoreSweep.changed_tracking`, both directions, because the rebuild that stops a managed default reversing an agent negation can also newly un-ignore a path the same Push then commits; and `sync_to_github` is reachable from the `git_sync` MCP tool, which an agent-scoped key may call on itself — a repeated `git add -f <ignored>` + sync loop yields a fresh removed set every time, each its own subject (a digest of the direction-tagged change set), so nothing upstream bounds it; note its `git_bloat`/`sync_failing` SIBLINGS stay unbudgeted, because those fire on the 60-second poller's cadence, which is the whole influence-not-location distinction) — reports through `platform_alerts.observe` with its kind's `budgeted_type` (`operator_queue_service.create_bounded_alert(_outcome)` stays as a thin delegate of the same path): a per-(agent, registered-type) pending-DEPTH budget (`OPERATOR_ALERT_MAX_PENDING_PER_TYPE`, default 5; DB-measured ⇒ Redis-independent, the #1632 primary-bound mirror; deliberately no rate cap — depth is rate-independent, a faster spray only reaches the cap sooner). The budget type is the kind's registered `budgeted_type` (the delegate's `_BUDGETED_ALERT_TYPES` frozenset is parity-tested against the registry; registering a type is a one-line reviewed act) and **every arm is fail-closed**: an unregistered type, an unreadable count, or a failed create suppresses the ALERT only — the FAILED/`SKILL_NOT_FOUND` execution rows stay the primary observability surface, and the caller sends the paired notification only on a `created` outcome so it can never outlive its queue item. Ordering in `_alert_skill_not_found` is pinned **dedup → budget → both creates** (a benign repeat of an already-pending command at cap stays a silent no-op, never a false "compromised" signal), and the agent-derived command is truncated (~200 chars, marker) on every echo surface. At the cap, ONE cooldown-gated (`OPERATOR_QUEUE_FLOOD_ALERT_COOLDOWN_SECONDS`) episode alert per window on the subject `alert_budget:<type>` (through `platform_alerts.observe`) — one pending row per subject is the cross-worker dedup backstop; the alert carries no `held` count and no agent-controlled text (context = `reason`/`alert_type`/`cap`[/`last_triggered_by` platform enum]). The classification is **CI-forced**: the AST caller-parity guard `tests/unit/test_1677_operator_alert_emitters.py` fails any unclassified `create_operator_queue_item` call site (both facade spellings), and its `_ALLOWED_CALLERS` dict is the **living caller inventory** — (path, qualname) + a one-line justification per entry (OSS tree only; the enterprise submodule owns its own twin). A sink-level default bound inside `create_item` was rejected on fail-direction grounds: it fails QUIETLY at the load-bearing poison-park create (a park happens only on a successful create), where the parity test fails LOUDLY at CI (#1890's lesson deliberately inverted).

### Complete broad list and the cursor walk (trinity-enterprise#815)

**The cut comes last.** `operator_queue_service.list_for_principal` (line 567) builds ONE WHERE (`_list_conditions`) for the page, `total` and the flag counts: the caller's accessible set, narrowed for an agent-scoped key by `narrow_to_agent_key` to `dependencies.principal_reach` (`{self} ∪ agent_permissions ∪ agents spawned with its current key`, ∩ the owner's set; pure DB, so a Docker fault cannot shrink it; a failed read keeps `{self}`; keyed on `mcp_scope == "agent"`, so a system key is not narrowed; an agent key with no agent identity is 403; trinity-enterprise#872), then by `agent_names` (`_effective_agents`: intersect only, ≤ 500 names, a blank name is 422), plus the machine about-a-person exclusion. `has_more` is read off the page (`limit + 1` rows), never off the count; `next_offset = offset + limit` while `has_more`, else null; `total` is a `COUNT` over the same WHERE.

**The walk** (opt-in: `cursor=start`, then each page's `next_cursor`). Within one walk no id is returned twice, and every row that matches both when the walk starts and when the walk reaches it is returned once, under inserts, endings, platform-alert priority changes and permission changes. The order is the offset order taken "as of" the watermark `W = start − WALK_WATERMARK_MARGIN_S` (300 s, `db/operator_queue.py:40`); platform-alert priorities come from a snapshot written to Redis when the walk starts (`opqueue:walk:<id>`, TTL `WALK_SNAPSHOT_TTL_S` = 1 h), and an alert raised mid-walk ranks 4. The token is unsigned base64url JSON `{v, w, k, f, s}` and carries no authority (every page re-applies the caller's visibility); `f` fingerprints the five caller filters only, so a permit change never breaks a walk. Refusals: a malformed token, `cursor` with `offset`, or a filter mismatch is 422 naming `cursor` (never a silent restart); an expired snapshot is 410 (restart with `cursor=start`); Redis unreachable or failing is 503 (offset paging still works). A last row whose key cannot be carried (`encode_cursor` caps the encoded JSON at 4096 bytes) gives `next_cursor: null` with `has_more: true` and a warning, never a truncated key. The one bound: an ending must commit within the margin of its own stamp; the five pending → ended writers call `_note_commit_lag`, which logs a breach at error.

**The MCP side** (`src/mcp-server/src/tools/operator_queue.ts`). A broad `list_operator_queue` under an agent-scoped key reads the permits first and strictly (`client.getPermittedAgents(name, {strict: true})` → `GET /api/agents/{name}/permissions?strict=true`, see [agent-permissions.md](agent-permissions.md)) and sends `{self} ∪ permitted` as `agent_names`, re-read on every page of a walk. A failed read returns `permissions_unavailable` (retryable) and lists nothing; more than 500 names or a request target over 8 KB returns `permit_set_too_large` (read per agent instead). The output always carries six keys — `count`, `total`, `has_more`, `next_cursor`, `next_offset`, `items` — and a field an older backend omits is `null` with a warning, so version skew never reads as complete. `filterQueueItemsForAgentScope` stays as a belt: if it drops a row, `total` is `null` with a warning.

### Database Delegation

**File**: `src/backend/database.py` (lines 1940-1989)

`DatabaseManager` delegates to `self._operator_queue_ops` (`OperatorQueueOperations()`):

| DatabaseManager Method | Delegates To | Line |
|----------------------|-------------|------|
| `create_operator_queue_item(agent_name, item)` | `create_item()` | 1944-1945 |
| `get_operator_queue_item(item_id)` | `get_item()` | 1947-1948 |
| `list_operator_queue_items(**kwargs)` | `list_items()` | 1950-1951 |
| `respond_to_operator_queue_item(...)` | `respond_to_item()` | 1953-1957 |
| `cancel_operator_queue_item(item_id)` | `cancel_item()` | 1959-1960 |
| `bulk_cancel_operator_queue_items(ids, accessible_agent_names)` (#1017) | `bulk_cancel_items()` | 1962-1963 |
| `clear_resolved_operator_queue_items(agent_name, accessible_agent_names)` (#1017) | `clear_resolved_items()` | 1965-1969 |
| `get_operator_queue_terminal_for_agent(agent_name, since_hours)` (#1017) | `get_terminal_items_for_agent()` | 1971-1974 |
| `mark_operator_queue_acknowledged(item_id)` | `mark_acknowledged()` | 1976-1977 |
| `mark_operator_queue_expired()` | `mark_expired()` | 1979-1980 |
| `get_operator_queue_stats(**kwargs)` | `get_stats()` | 1982-1983 |
| `get_operator_queue_responded_for_agent(agent_name)` | `get_responded_items_for_agent()` | 1985-1986 |
| `operator_queue_item_exists(item_id)` | `item_exists()` | 1988-1989 |
| `count_operator_queue_pending_for_agent(agent_name, item_type=None)` (#1632; `item_type` #1677) | `count_pending_for_agent()` | — |
| `list_operator_queue_items_walk(**kwargs)` (trinity-enterprise#815) | `list_items_walk()` | 3839-3841 |
| `operator_queue_walk_alert_priorities(**kwargs)` (trinity-enterprise#815) | `walk_alert_priorities()` | 3843-3844 |

The `item_type` pass-through (#1677) is load-bearing: the budget helper swallows every exception, so a facade that dropped the kwarg would silently void the whole budget — pinned by `test_1677_operator_alert_budget.py`'s real-facade test.

---

## Data Layer

### Database Table

**Table**: `operator_queue` (in `src/backend/db/schema.py:981-1005`)

```sql
CREATE TABLE IF NOT EXISTS operator_queue (
    id TEXT PRIMARY KEY,
    agent_name TEXT NOT NULL,
    type TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    priority TEXT NOT NULL DEFAULT 'medium',
    title TEXT NOT NULL,
    question TEXT NOT NULL,
    options TEXT,                    -- JSON array for approval type
    context TEXT,                    -- JSON object metadata from agent
    execution_id TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT,
    response TEXT,
    response_text TEXT,
    responded_by_id TEXT,
    responded_by_email TEXT,
    responded_at TEXT,
    acknowledged_at TEXT,
    cleared_at TEXT,                 -- #1017: NULL = visible; set = hidden by Clear All (Resolved tab)
    FOREIGN KEY (responded_by_id) REFERENCES users(id)
)
```

**Migration** (#1017): `operator_queue_cleared_at` (`src/backend/db/migrations.py:_migrate_operator_queue_cleared_at`, line 2386-2402) — `ALTER TABLE operator_queue ADD COLUMN cleared_at TEXT` via `_safe_add_column`. Rationale (from the migration docstring): clearing the Resolved tab **hides** rows rather than deleting them — a DELETE would let the 5s sync loop resurrect any item whose agent-file entry still says 'pending' (always true for expired items, which are never written back, and for cancelled items whose status flip hasn't been written back yet). Actual deletion is the retention sweep's job (#1142).

**Indexes** (`src/backend/db/schema.py:1313-1317`):
```sql
CREATE INDEX IF NOT EXISTS idx_operator_queue_agent ON operator_queue(agent_name);
CREATE INDEX IF NOT EXISTS idx_operator_queue_status ON operator_queue(status);
CREATE INDEX IF NOT EXISTS idx_operator_queue_priority ON operator_queue(priority);
CREATE INDEX IF NOT EXISTS idx_operator_queue_type ON operator_queue(type);
CREATE INDEX IF NOT EXISTS idx_operator_queue_created ON operator_queue(created_at DESC);
```

### Database Operations

**File**: `src/backend/db/operator_queue.py` (495 lines) -- `OperatorQueueOperations` class

| Method | Line | Description |
|--------|------|-------------|
| `_row_to_item(row)` | 19-42 | Convert DB row (19 columns) to dict, JSON-parses options and context. `cleared_at` is `row[18]` — it must stay positionally LAST in `_SELECT_COLS` (line 44-50, #1017) |
| `create_item(agent_name, item)` | 52-88 | INSERT OR IGNORE from agent JSON data. Extracts execution_id from `context.execution_id` |
| `get_item(item_id)` | 90-102 | SELECT single item by ID (no `cleared_at` filter) |
| `list_items(..., include_cleared=False)` | 915-1034 | Filtered list with dynamic WHERE clauses. `include_cleared: bool = False` (#1017) — cleared rows (`cleared_at IS NOT NULL`) are excluded by default; only listing honors this — `get_item` and the sync-service accessors never filter on `cleared_at`, and the Workspace's ended-asks listing passes `include_cleared=True` (Clear All is the operator's hygiene, #611). `hide_ended_before` (#611) drops rows that ended before a cutoff. Sort: pending first by priority then created_at DESC; ended rows by `coalesce(disposed_at, responded_at, created_at)` DESC (#611, #627 AC6). `exclude_request_id_prefixes` (trinity-enterprise#815): the machine about-a-person exclusion as a SQL condition (`_request_id_not_prefixed_ci`: equal to `is_about_a_person` on SQLite and on a UTF-8, non-Turkic PostgreSQL database; under a `tr`/`az` collation a legacy upper-case row passes SQL and the belt drops it, `total: null` + warning — case-insensitive, leading whitespace ignored exactly as `str.strip()` does, U+212A and U+0130 rewritten to Python's `.lower()` form first, NULL `request_id` kept) |
| `list_items_walk(*, watermark, snapshot, after, limit, **filters)` (trinity-enterprise#815) | 1117-1141 | One page of the keyset walk, `(item, key)` pairs. Sort `(sec, prk, st, id)` taken "as of" the watermark `W = start − 300 s` (`sec = 0` when pending or ended after `W`), platform-alert priorities from the walk's Redis snapshot (an alert raised mid-walk ranks 4). The after-cursor predicate, ORDER BY and read-back key columns share one set of expression objects (`_walk_query`). `walk_alert_priorities` takes the snapshot; `_note_commit_lag` logs at error when one of the five pending → ended writers commits past the margin |
| `respond_to_item(...)` | 179-221 | UPDATE status=responded WHERE status=pending. Sets response, responded_by_id, responded_by_email, responded_at. **Race marker (#1017)**: `rowcount == 0` with an existing row means the item left 'pending' between the router's check and the UPDATE — returns the current item with `_status_conflict: True` so the router can 409 instead of returning a silent 200 |
| `cancel_item(item_id)` | 223-239 | UPDATE status=cancelled WHERE status=pending |
| `bulk_cancel_items(ids, accessible_agent_names)` (#1017) | 241-280 | Single UPDATE status=cancelled WHERE status=pending AND id IN (...). Tri-state scoping: `None` = no filter (admin), empty set = no-op (returns 0), non-empty = SQL-side `agent_name IN (...)`. Returns rowcount |
| `clear_resolved_items(agent_name, accessible_agent_names)` (#1017) | 282-327 | UPDATE SET cleared_at=now WHERE status IN ('acknowledged','cancelled','expired') AND cleared_at IS NULL. A **hide flag, NOT a DELETE** — the 5s sync loop re-creates any DB-missing item whose agent-file entry still says 'pending' (always true for expired items, and for cancelled items whose flip hasn't been written back yet), so a DELETE would resurrect them; actual deletion is the retention sweep's job (#1142). `responded` rows are intentionally kept (sync service still has to deliver the answer). Same tri-state scoping; optional `agent_name` narrows further. Returns rowcount |
| `mark_acknowledged(item_id)` | 329-340 | UPDATE status=acknowledged WHERE status=responded. Sets acknowledged_at |
| `mark_expired()` | 342-358 | UPDATE status=expired WHERE status=pending AND expires_at < now. Returns count |
| `get_stats()` | 360-445 | Aggregate counts by status, type (pending), priority (pending), agent (pending). Calculates avg_response_seconds and responded_today |
| `get_pending_item_ids()` | 447-452 | SELECT id WHERE status=pending |
| `get_responded_items_for_agent(agent_name)` | 454-466 | SELECT WHERE agent_name=? AND status=responded (for sync service write-back) |
| `get_terminal_items_for_agent(agent_name, since_hours=168)` (#1017) | 468-488 | SELECT WHERE agent_name=? AND status IN ('cancelled','expired') AND created_at >= `iso_cutoff(since_hours)` — created_at-bounded (no per-status timestamp column) so the per-agent 5s sync query stays cheap. Deliberately NOT filtered on `cleared_at` — hidden items still need their flip delivered. Feeds the terminal-status write-back |
| `item_exists(item_id)` | 490-495 | SELECT 1 existence check |

**List query sort order** (line 156-169):
```sql
ORDER BY
    CASE status WHEN 'pending' THEN 0 ELSE 1 END,
    CASE priority
        WHEN 'critical' THEN 0
        WHEN 'high' THEN 1
        WHEN 'medium' THEN 2
        WHEN 'low' THEN 3
        ELSE 4
    END,
    created_at DESC
LIMIT ? OFFSET ?
```

---

## Agent Protocol

### File Format

Agents write to `~/.trinity/operator-queue.json`:

```json
{
  "$schema": "operator-queue-v1",
  "requests": [
    {
      "id": "approval-<execution_id>-deploy",
      "type": "approval",
      "status": "pending",
      "priority": "high",
      "title": "Short summary",
      "question": "Full description. Markdown supported.",
      "options": ["approve", "reject"],
      "context": { "key": "value" },
      "created_at": "2026-03-07T10:00:00Z",
      "expires_at": "2026-03-09T10:00:00Z"
    }
  ]
}
```

**Request ids are per-agent scoped (#1631, shipped)** — the item `id` is now a platform-minted `uuid.uuid4().hex` (the global row handle; REST/MCP/frontend lookups unchanged), and the agent-authored correlation string lives in a nullable `request_id` column with `UNIQUE(agent_name, request_id)`. `create_item` mints the uuid, stores `request_id`, and targets `on_conflict_do_nothing` at `(agent_name, request_id)` — a same-agent re-insert stays idempotent (re-reads and returns the surviving row's uuid) while two agents reusing the same string no longer collide (previously the second agent's item was silently swallowed by the global PK). The sync loop's `item_exists`, `mark_acknowledged`, the `_create_failures` quarantine map, and `_write_responses_to_agent` are all keyed on `(agent_name, request_id)`, closing the cross-agent write where agent B's acknowledgement flipped agent A's row. A guard rejects (log-once, bounded) agent-authored ids using reserved platform prefixes so an agent can't pre-claim the platform's own alert ids (the guarded prefix set is extended by #1632 — see the ingestion caps below). The #1402 contract still mandates execution-id-derived ids (`approval-{execution_id}-{slug}`), which make a re-park under pull-mode re-delivery idempotent.

**Ingestion caps (#1632, shipped).** Agent field values are bounded at ingestion: `title` ≤300 chars and `question` ≤4000 chars are truncated-with-marker (since #3243 a new entry over the authoring caps — title >120, >5 options, an option >60 chars or a `(something else)` lookalike — is held as `invalid_title` / `invalid_options` first, so the title truncation is reached only with `OPERATOR_QUEUE_ASK_TITLE_MAX_CHARS` raised above 300); `context` >8 KiB and `options` >4 KiB collapse to a marker; an unknown `priority` becomes `medium`; **`created_at` is ignored and set to ingest time** (a future date can no longer pin the item atop the sort); the agent-authored `request_id` must be ≤256 chars and match `^[A-Za-z0-9._:-]+$`, and must **not** use a platform-reserved prefix (`queue-flood-`/`poison-`/`cb-dormant-`/`sync-failing-`/`git-bloat-`/`skill-not-found-`/`val_`/`system-seed-`/`base-image-stale-`/`alert-budget-`/`db-backup-`/`log-archive-`/`sub-headroom-`/`gitignore-untracked-`/`skills-legacy-adoption-`/`gate-`/`effect-unguarded-`) or it is rejected. Per-agent pending depth is capped (default 25) and creation is rate-limited (60/60s per agent, 300/60s fleet); items over the cap are **held** (left `pending` in the file, re-evaluated on a later cycle), not dropped, trigger one aggregated `queue-flood-*` operator alert per episode, and the file carries a `platform.ingestion` block saying why (#3130). Platform-minted rows never count toward an agent's cap (#3130). See "Ingestion caps (#1632)" under the Sync Service. These bounds apply **only** to the agent-authored file path — platform-created items (poison-park, validation alerts, internal breaker/skill/git alerts, the #1816 system-agent base-image staleness / start-failure alarms) bypass them; since #1677 the *agent-influenceable* platform kinds (those with a `budgeted_type`: `queue_flood`, `skill_not_found`, `effect_unguarded`, `gitignore_untracked` and `workspace_problem_report`) are additionally bounded by a per-(agent, type) pending budget inside `platform_alerts.observe`'s locked create, with one `alert_budget:<type>` episode alert at the cap (see "Platform exemption & emitter budget (#1677)").

### Async contract — fire-and-park (#1402)

Operator communication is **asynchronous by design**: an agent parks a request and **ends its turn** — it never polls or blocks in-turn waiting for a human (a blocked turn would pin a worker/slot for its whole timeout budget). Responses are written back to the agent's file within ~5s of the operator responding (running agents only) and are processed at the start of a **later** turn. Consequences the contract documents to agents (platform prompt + `docs/TRINITY_COMPATIBLE_AGENT_GUIDE.md`):

- Agents with no future turn (one-shot triggers, no schedule/heartbeat) must embed resume instructions in the request; the respond→re-trigger dispatch path is a deferred follow-up (#1630).
- Words in a conversation ("approved", "go ahead") are not an answer while an approval is pending: the agent does not act on them and says where to answer, because the recorded answer may run the proposal itself. Guidance to the model, not a hold (abilityai/trinity-enterprise#1631).
- `expires_at` is recommended on gating requests; `expired` ⇒ "not approved — do not proceed".
- Irreversible-and-un-confineable effects (agent's own keys / `gh` / `curl`) are gated by parking an `approval` FIRST — an authored, honor-system contract (the agent owns its queue file), not a security boundary.

### Platform-created items: poison-park (#1081 Phase 3 / #1402)

The lease reaper (`services/lease_reaper_service.py`) reports a poison-parked task through `platform_alerts.observe` (no agent-file leg) when a pull-claimed task exceeds `MAX_REDELIVERY`: kind `poison`, subject `poison:{execution_id}` (one pending row per execution; it never expires and only a person ends it), type `alert`, priority `high`, observed BEFORE the row is CAS-failed, and a `failed` write parks nothing so the next pass retries (alert-first ordering — a crash between the two leaves the row re-findable rather than invisibly parked). The sync service's write-back path delivers responses for DB-only items the same as file-originated ones.

### Status Lifecycle

```
Agent creates -> pending -> responded (by a person) -> acknowledged (by agent)
                         -> cancelled (by a person — single cancel or bulk Clear All)
                         -> expired (by the platform, once expires_at passed)
                         -> cancelled by the PLATFORM (platform alerts only, #3246:
                            condition_cleared, or superseded by the upgrade sweep)
```

### Platform alerts — one row per subject (#3246)

A platform alert is a **condition**, not a message (requirements §26.14). `services/platform_alerts.py::observe(agent, kind, key, …)` files at most one pending row per subject `<kind>:<key>` — the partial unique index `uq_operator_queue_pending_subject` enforces it — and a newer reading updates that row in place: `last_seen_at`, `context.seen_count` + 1, `expires_at` moved to the last reading + the kind's lifetime (14 days, `OPERATOR_PLATFORM_ALERT_LIFETIME_DAYS`; a fixed 30-day net for edge-triggered kinds). It no longer stays pending until someone acknowledges it: `clear` / `reconcile` end it `cancelled` with `disposed_by = 'platform'`, `disposition_reason = 'condition_cleared'`, and otherwise it expires. After a person ends one, the same reading files nothing for 7 days (`OPERATOR_PLATFORM_ALERT_SNOOZE_DAYS`) unless the priority rises or a material key changes; for the episode kinds (flood, budget, gitignore, backup, log archive) the material key is the episode marker, so only re-reads of the ended episode are snoozed and a new episode files at once (requirements §26.14 names each marker). The surfaces read a platform ending as "Ended by the platform — the condition cleared" and show "seen N times · last seen <when>" on a pending alert seen more than once (QueueCard, QueueItemDetail, `/m`).

**Every in-repo platform emitter is on the seam** — #3246 moved four families (subscription headroom (`_sub-headroom`), legacy skills-library adoption (`_skills-sync`), the system agent's stale base image / start failure, the agent circuit breaker's dormant alarm) and #3254 moved the rest, so the ratchet `EMITTERS_NOT_YET_ON_SEAM` is empty and forbids a new emitter off the seam. The upgrade sweep collapses the backlog for every kind whose subject it can derive; #3254 runs it a second time (`platform_alert_subjects_resweep` / Alembic `0111_platform_alert_resweep`) over the subject-less rows the moved emitters filed before their move, and the subject's existing holder keeps the slot whatever its age.

Since trinity-enterprise#611 the same UPDATE writes the endings ledger: `disposition` answered | cancelled | expired, `disposed_by` person | timeout | platform (platform alerts only, #3130/#3246) | agent (an agent's own replace, #3247), `disposed_at`, and for a cancel the optional `disposition_reason` (+ `batch_id` for a sweep). `acknowledged` is a delivery fact, not an ending — its row keeps `disposition = answered`.

Cancellations and expirations are propagated back to the agent on the next sync cycle (#1017): still-`pending` entries in the agent's file are flipped in place to their terminal DB status (`cancelled` or `expired`) so the agent stops waiting on them (entries missing from the file are never appended — there is nothing to deliver).

### Prompt Integration

The "Operator Communication" instructions agents receive — `ask_operator` / `get_my_ask` by their bare names (trinity-enterprise#611), the three request types, the #1402 fire-and-park contract, derived request ids, the deadline and re-ask rules, and the queue file as the two-release fallback with its schema and hygiene — live in `src/backend/services/platform_prompt_service.py` (`PLATFORM_INSTRUCTIONS`), injected per invocation via `--append-system-prompt` on the push dispatch path. Sentinel phrases are test-locked by `tests/unit/test_1402_prompt_contract.py`.

**Historical note**: the old file-based injection (`config/trinity-meta-prompt/prompt.md` → agent-side `/api/trinity/inject` with staleness re-injection) was removed in #136 — `docker/base-image/agent_server/routers/trinity.py` now serves only a static status endpoint. `prompt.md` remains as a reference copy kept in sync with the canonical section (parity-checked by the same test); deleting it is a candidate cleanup. Pull-claimed turns compose the same instructions via `services/pull_coordination_service.py` (#1629, fix #1633 — fail-open: a composition error runs the turn with the caller prompt only rather than blocking the claim).

---

## Side Effects

- **WebSocket broadcast**: `operator_queue_new` -- When new items are synced from agents (sync service). The #1632 flood alert (once per over-cap episode, #3130, from the single leader worker) and the #1677 budget episode no longer ride it: since #3254 both report through `platform_alerts.observe`, which sends the thin `operator_queue_sync` (identifiers only, keyed by the host agent) when a rendered field changed
- **Operator-queue item** (#1632, #3130): a `type:"queue_flood"` (labelled "Heads up", acknowledge-only), priority `high` `queue-flood-*` summary item reported through `platform_alerts.observe` (subject `queue_flood:<reason>`, budgeted) when an agent exceeds its per-agent ingestion depth/rate limit or writes an oversized queue file; un-guessable id so the agent can't pre-suppress it; one pending row per over-cap episode (edge-triggered, re-read at most every 6 h while it lasts, ended by the platform when it ends; a person's acknowledgement snoozes re-reads of that episode only, `episode_started_at`), never counted toward the agent's own depth
- **Operator-queue item** (#1677): a `type:"alert"`, priority `high` episode item on the subject `alert_budget:<type>`, reported through `platform_alerts.observe` when an agent hits its per-(agent, type) platform-alert budget (one pending row per subject = cross-worker dedup; prefix `alert-budget-` reserved so the agent can't pre-suppress it); no `held` count, no agent-controlled text; at most one reading per `OPERATOR_QUEUE_FLOOD_ALERT_COOLDOWN_SECONDS` window per (agent, type); no clear site (each further refusal re-reads it, otherwise its 14-day lifetime ends it); each reading carries `filled_by`, a digest of the ids of the pending rows filling the budget (a material key), so after a person ends it a refusal while the same rows fill the budget is snoozed, and once a filling row resolves and a new one takes its slot the next refusal files (an unreadable set leaves `filled_by` null, and the reading files); broadcast as the seam's `operator_queue_sync` when a rendered field changed
- **WebSocket broadcast**: `operator_queue_responded` -- When operator submits response (router, line 255-264)
- **WebSocket broadcast**: `operator_queue_acknowledged` -- When agent acknowledges response (sync service, line 173-184)
- **WebSocket broadcast**: `operator_queue_cleared` (#1017) -- One event per bulk-cancel (`scope: "pending"`) or clear-resolved (`scope: "resolved"`) operation; all connected clients refetch
- **Audit log** (#1017): `AuditEventType.OPERATOR_QUEUE` with `event_action="bulk_cancel"` (details: cancelled/skipped counts + the ids actually cancelled + `batch_id` + `has_reason`, #611) or `event_action="clear_resolved"` (details: cleared count + agent_name) -- only when the operation actually touched rows
- **Audit log** (trinity-enterprise#611): `answered`, `cancelled` (`has_reason`), `expired` (`source=system`) — one row per transition from the ask sink; `operator_resume_dispatch` (`EXECUTION`) now also records ending wakes (`queue_item_ids`, `disposition`, `batch_id`, status incl. `skipped_not_running`)
- **Execution** (trinity-enterprise#611): an opted-in agent is woken on ANY ending — trigger `operator_response` for an answer, `operator_ending` for a cancel or an expiry (one per agent per event)
- **File write**: Response data (and #1017 terminal-status flips, cancelled/expired) written back to agent container JSON via `AgentClient.write_file()` (sync service, line 267-286)
- **NavBar badge**: Updates pending count in real time via WebSocket events and polling

---

## Error Handling

| Error Case | HTTP Status | Message | Source |
|------------|-------------|---------|--------|
| Item not found | 404 | "Queue item not found" | `operator_queue.py:215,230,281` |
| Respond to non-pending | 400 | "Cannot respond to item with status '{status}'" | `operator_queue.py:235-239` |
| Respond/cancel race (#1017) | 409 | "Item is no longer pending (now '{status}') — response was not recorded" (cancel: "— it was not cancelled") | via the `_status_conflict` DB marker, raised by the ask sink as `AskConflict` |
| Answer after the deadline (#611) | 409 | `{code: "expired", message}` | respond CAS predicate `expires_at > now` |
| Not a person (#611) | 403 | `{code: "person_required", message}` | `dependencies.reject_non_person_principal` (respond / cancel / bulk-cancel) |
| Readback by anyone but the agent itself (#611) | 403 | `{code: "agent_identity_required", message}` | `dependencies.get_self_acting_agent` |
| Cancel reason > 500 chars (#611) | 422 | Validation error | Pydantic `OperatorCancel` / `BulkCancelRequest` |
| Cancel non-pending | 400 | "Cannot cancel item with status '{status}'" | `operator_queue.py:286-290` |
| Inaccessible agent | 403 | "Access denied" | `_assert_agent_accessible()` (`operator_queue.py:73-76`) |
| List: agent key with no agent identity (trinity-enterprise#815) | 403 | "agent key carries no agent identity" | `operator_queue_service.narrow_to_agent_key` |
| List: `agent_names` over 500 or blank (trinity-enterprise#815) | 422 | "agent_names: …" | `operator_queue_service.listing._effective_agents` |
| List: malformed cursor, `cursor` with `offset`, filter mismatch (trinity-enterprise#815) | 422 | "cursor: …" / "cursor and offset cannot be combined…" | `operator_queue_service.decode_cursor` / `list_for_principal` |
| List: walk snapshot expired (trinity-enterprise#815) | 410 | "this walk has expired; restart with cursor=start" | `operator_queue_service.listing._load_walk_snapshot` |
| List: walk without Redis (trinity-enterprise#815) | 503 | "cursor walks need Redis, …" | `operator_queue_service.listing._walk_redis` |
| Bulk-cancel ids out of bounds (#1017) | 422 | Validation error (`ids` 1-500 items) | Pydantic `BulkCancelRequest` |
| Missing response body | 422 | Validation error (Pydantic) | FastAPI automatic |
| Unauthenticated | 401 | "Not authenticated" | `get_current_user` dependency |
| Invalid JSON in agent file | -- | Logged as warning, skipped | `operator_queue_service/ingest.py` |
| Agent unreachable | -- | Silently skipped (no log) | `operator_queue_service/ingest.py` |
| Write-back failure | -- | Logged as warning/error | `operator_queue_service/write_back.py` |

Note: bulk-cancel never errors on individual ids — non-pending or inaccessible ids are silently skipped and reported in the `skipped` count. An empty accessible-agent set (zero-agent user) is a no-op (`cancelled: 0` / `cleared: 0`), not a 403.

---

## Testing

### Test Files

- `tests/test_operator_queue.py` -- registered in `tests/registry.json`
- `tests/test_ops_clear_all.py` (#1017, 20 tests) -- registered in `tests/registry.json`
- `tests/unit/test_ent611_ask_endings.py` (trinity-enterprise#611 PR A, endings) and `tests/unit/test_ent611_native_ask.py` (PR B: the atomic native create, the file-contract exclusion, `raise_ask`, replay, re-asks, caps, the route and the poller's side of the seam)
- `src/mcp-server/src/operator_queue.test.ts` + `src/mcp-server/src/access-wiring.test.ts` (`get_my_ask`, `ask_operator`, `withdraw_ask`: identity from the key, the field pick, named refusals)
- `tests/unit/test_ent901_withdraw_ask.py` (the withdraw CAS, sink, route, prompt contract, Workspace projection, Ended asks line)
- `tests/unit/test_ent715_queue_person_fields.py` (trinity-enterprise#715: the machine view allowlist, the heads-ups through their real emitters, the write-back, the trigger; trinity-enterprise#780: every handler driven with real agent and system keys, the door census, the backend read census)
- `src/frontend/tests/unit/operatorQueueReask.spec.js` (the re-ask badges, mounted)
- `tests/unit/test_ent815_broad_list_agent_scope.py` (trinity-enterprise#815: the saturated-window test, agent-key narrowing, `agent_names`, the SQL about-a-person exclusion, `total`/`has_more`/`next_offset`, `permissions?strict=true`)
- `tests/unit/test_ent815_queue_walk.py` (trinity-enterprise#815: the keyset walk under inserts, the five end writers, alert priority changes and permission changes between pages, a hypothesis property test, strict token decoding, the 410, the commit-lag bound)
- `src/frontend/e2e/operations-bounded-lists.spec.js` (#3451, `@smoke`, hermetic): page = window on all four list tabs at 1440×900 and 768×1024 in both themes; the list fills the remaining height (+300 px window → +300 px list on every tab); a short window keeps the 20rem floor and the page height ignores item count; Load more rows survive the poll; the reader's row stays put through a held queue poll, Load more + the executions poll and a WebSocket notification; keyboard scroll; filter change → top; ticking a row and runs starting do not move the list
- `src/frontend/tests/unit/operationsBoundedLists3451.mount.spec.js` + `boundedRegion3451.mount.spec.js` (#3451, mounted: one region per tab, the unbroken flex chain, totals outside, Load more last, scroll kept on a poll and reset on a filter change, bulk actions and running count off the stack above the list, the stale banner held through an in-flight poll)
- `src/mcp-server/src/operator_queue_list.test.ts` (trinity-enterprise#815: `agent_names` from a strict permissions read, fail-loud `permissions_unavailable`, the request guard, the always-present paging keys, version skew, the opt-in cursor walk)

### Test Categories

`test_operator_queue.py`:
- **Authentication** (6 tests): All endpoints require JWT auth
- **List items** (10 tests): Structure, pagination, filters, validation
- **Get item** (2 tests): Found and not found cases
- **Stats** (6 tests): Response structure and field types
- **Respond** (5 tests): Happy path, already responded, not found, validation
- **Cancel** (3 tests): Happy path, already responded, not found
- **Agent items** (5 tests): Per-agent queries, filters, empty results

`test_ops_clear_all.py` (#1017):
- **TestClearAllAuthentication**: bulk-cancel / clear-resolved / notifications dismiss-all require JWT
- **TestBulkCancel**: only listed pending ids cancelled, skipped counting, ids validation (1-500)
- **TestRespondConflictMarker**: respond after cancel returns 409, response not recorded
- **TestClearResolved**: hides acknowledged/cancelled/expired (sets `cleared_at`, rows drop out of listings), keeps responded + pending, optional agent_name filter, idempotency
- **TestDismissAllNotifications**: Notifications-tab Clear All counterpart (`POST /api/notifications/dismiss-all`)
- **TestClearAllAccessControl**: tri-state accessible-agent scoping (admin = unfiltered; empty set = no-op)

### Prerequisites

- Backend running at `http://localhost:8000`
- Admin user authenticated
- Queue items present (seeded by sync service or direct DB insert)

### Test Steps

1. **List items**: `GET /api/operator-queue` -> 200 with `{items, count}`
2. **Filter by status**: `GET /api/operator-queue?status=pending` -> only pending items
3. **Get stats**: `GET /api/operator-queue/stats` -> `{by_status, by_type, ...}`
4. **Respond to item**: `POST /api/operator-queue/{id}/respond` -> 200, status=responded
5. **Cancel item**: `POST /api/operator-queue/{id}/cancel` -> 200, status=cancelled
6. **Bulk cancel** (#1017): `POST /api/operator-queue/bulk-cancel` with `{"ids": [...]}` -> 200 `{cancelled, skipped}`; listed pending items become cancelled
7. **Clear resolved** (#1017): `POST /api/operator-queue/clear-resolved` -> 200 `{cleared}`; acknowledged/cancelled/expired rows get `cleared_at` set and drop out of listings (rows are NOT deleted — retention sweep #1142), responded rows remain visible

---

## Complete Data Flow

### Flow 1: Agent Creates Request -> Operator Sees It

```
1. Agent writes ~/.trinity/operator-queue.json with new request (status=pending)
2. OperatorQueueSyncService._poll_cycle() runs every 5s
3. _sync_agent() reads file via AgentClient.read_file()
4. New item detected (not in DB) -> db.create_operator_queue_item()
5. WebSocket broadcast: {type: "operator_queue_new", data: {...}}
6. websocket.js dispatches to operatorQueueStore.handleWebSocketEvent()
7. Store calls fetchItems() -> GET /api/operator-queue
8. Operations.vue re-renders with new card
9. NavBar badge count updates via computed pendingCount
```

### Flow 2: Operator Responds to Request

```
1. User clicks option button or types answer in QueueCard.vue
2. submitApproval() / submitAnswer() calls store.respondToItem()
3. POST /api/operator-queue/{id}/respond -> router respond_to_queue_item()
4. Router validates item exists and status=pending
5. db.respond_to_operator_queue_item() -> UPDATE status=responded
6. Router broadcasts WebSocket: {type: "operator_queue_responded", data: {...}}
7. Store optimistic update: item.status = 'responded'
8. Store auto-advances: expands next open item
9. Next sync cycle: _sync_agent() finds responded items via db.get_operator_queue_responded_for_agent()
10. _write_responses_to_agent() updates matching items in agent JSON, or reconstructs missing items from DB
11. Agent reads updated JSON, processes response, sets status=acknowledged
12. Next sync cycle detects acknowledged -> db.mark_operator_queue_acknowledged()
13. WebSocket broadcast: {type: "operator_queue_acknowledged", data: {...}}
```

### Flow 3: Item Expiration

```
1. Agent creates request with expires_at field (stored ISO-Z, trinity-enterprise#611)
2. OperatorQueueSyncService._poll_cycle() resets _changed_this_cycle, then calls ask_service.expire()
3. db.mark_operator_queue_expired(): bounded candidate select, then per-id CAS
   UPDATE status=expired, disposition=expired, disposed_by=timeout WHERE status=pending
4. The sink audits `expired` per row (source=system) and hands the rows to the observers:
   the ent#329 wake sends each opted-in, running filer ONE `operator_ending` turn carrying
   "Denied by timeout; do not re-ask the same action without new information."
5. The cycle's ONE thin `operator_queue_sync` trigger announces it; the write-back flips
   the agent's file entry to expired
6. Meanwhile, an answer to a row past its deadline but not yet swept is 409 `expired`
```

### Flow 4: Response Delivery After Container Restart

```
1. Operator responds to item while agent is running (response stored in DB as status=responded)
2. Agent container restarts -- filesystem wiped, ~/.trinity/operator-queue.json lost
3. Next sync cycle: _sync_agent() reads file -> not found (file_exists=False)
4. Service creates empty queue_data instead of returning early
5. db.get_operator_queue_responded_for_agent() finds responded items in DB
6. _write_responses_to_agent(file_exists=False) called
7. No items in agent's requests array -> all responded items are "missing" from seen_ids
8. Reconstruction loop appends full request entries (from DB data) to requests array
9. client.write_file() writes new operator-queue.json to agent
10. Agent server's files.py:360 creates .trinity/ directory automatically (mkdir parents=True)
11. Agent reads reconstructed JSON, finds responded items, processes them normally
```

### Flow 5: Clear All on Needs Response (#1017)

```
1. Operator on the Needs Response tab clicks "Clear All" (data-testid ops-clear-all)
2. ConfirmDialog states only what the platform delivers (#611): each agent's queue
   file is marked cancelled (it reads that on its next turn), and running agents set
   to wake when their asks end are woken now, one turn per agent; affects all operators
3. confirmClearAll() -> operatorQueueStore.bulkCancel(openItems ids)
   (only the rendered ids — a sync-race item the operator never saw is untouched)
4. POST /api/operator-queue/bulk-cancel {ids, reason?} (a person only, #611) ->
   ask_service.bulk_cancel() -> db.bulk_cancel_operator_queue_items(): ONE UPDATE
   status=cancelled + the endings ledger + one batch_id WHERE status=pending AND
   id IN (...) [+ agent scoping]; re-select by batch_id = exactly the rows it flipped
5. Audit log (bulk_cancel: batch_id + the ids actually cancelled) + one WS broadcast
   {type: "operator_queue_cleared", data: {scope: "pending", count}} + one ending wake
   per opted-in running agent (trigger operator_ending, #611)
6. All connected clients refetch; cancelled items move to the Resolved tab
   (resolvedItems now includes cancelled/expired), rendered with a gray badge
7. Concurrent respond on a just-cancelled item: router status check passed but the
   UPDATE ... WHERE status='pending' hits 0 rows -> DB returns _status_conflict
   -> router 409 -> store shows "your response was not recorded" and refetches
8. Next sync cycle: get_operator_queue_terminal_for_agent() (168h window,
   cancelled+expired, not filtered on cleared_at) -> still-'pending' entries
   in the agent's operator-queue.json flipped to their terminal status in
   place -> agent stops waiting
```

Clear All on **Resolved** instead calls `clearResolved()` -> `POST /api/operator-queue/clear-resolved` -> sets `cleared_at` on acknowledged/cancelled/expired rows so they drop out of listings (`responded` kept visible for write-back delivery; rows are NOT deleted — a DELETE would be resurrected by the sync loop, actual deletion deferred to retention sweep #1142) -> same WS event with `scope: "resolved"`. Clear All on **Notifications** calls `notificationsStore.dismissAll()` -> `POST /api/notifications/dismiss-all` (broadcasts `notifications_cleared`; see [agent-notifications.md](agent-notifications.md)).

---

## UI Layout

```
+--------------------------------------------------------------------+
| Operations                                                          |
| 3 pending responses, 2 notifications                               |
|                                                                     |
| [Needs Response (3)] [Notifications (2)] [Health*] [Executions]     |
|                                          [Resolved]  [↻ Refresh]    |
| (* Health tab admin-only)                                           |
|                                                                     |
|  === Needs Response tab ===                                         |
| +-- Card (expanded) --------------------+                           |
| | (DA) deploy-agent . 2m ago         X  |                           |
| | Deploy PR #47 to production?          |                           |
| | [Needs approval] [critical]           |                           |
| | ____________________________________  |                           |
| | PR #47 has 47 changed files...        |                           |
| |                                       |                           |
| | > Show details                        |                           |
| |                                       |                           |
| | [Approve] [Reject] [Defer]           |                           |
| | [Add a note...          ] [Send]      |                           |
| +---------------------------------------+                           |
|                                                                     |
|  === Notifications tab ===                                          |
| [Agent v] [Type v] [Priority v] [Status v] [ ] Show dismissed      |
| [Pending: 2] [Acknowledged: 5] [Total: 7] [Agents: 3]             |
| +-- notification row ----------------------+                        |
| | [ ] (!) agent-name . 5m ago              |                        |
| |     [URGENT] Task completed              |   [pending] [✓] [✕]   |
| +------------------------------------------+                        |
+--------------------------------------------------------------------+
```

---

## Design Decisions

| Decision | Choice | Rationale |
|----------|--------|-----------|
| Consolidation | 3-tab unified page | Reduce nav clutter; one place for all agent-to-operator communication. Removed standalone Events and Alerts pages; Cost Alerts tab removed with process engine deletion (#430) |
| Layout | Single-column card feed | Calm, inbox-like -- not a dense operational dashboard |
| Tab naming | "Needs Response" not "Open" | Clearer call-to-action; tells operator what's expected |
| Combined NavBar badge | Sum of queue + notifications | Single badge reduces cognitive load; operator sees total attention items at a glance |
| Critical detection | Any of: critical queue item, urgent notification | Red+pulse badge catches attention for any category of urgent item |
| Legacy route redirects | `/events` redirects to Operating Room; `/alerts` redirect is stale (tab removed) | Original migration; `/alerts` redirect not yet cleaned up after Cost Alerts removal |
| Deep linking | `?tab=` query param | Shareable URLs for specific tabs; no hard page reloads |
| Extracted panels | NotificationsPanel as a component | Reusable; keeps OperatingRoom.vue small; panel owns its own fetch/filter logic |
| Agent identity | Avatar + name on every card | Users associate items with agents, not types |
| Response UX | Inline expand with auto-advance | Process items sequentially like messages |
| Context display | Collapsible "Show details" | Keep cards clean, details on demand |
| Type labels | "Needs approval" / "Question" / "Heads up" | Business-friendly, not technical jargon |
| Alert response | "Got it" button | Low friction acknowledgement |
| Sync direction | Platform polls agents | Agents don't need to know about the platform API |
| Poll interval | 5 seconds (sync service), 10s (queue frontend), 60s (alerts/notifications) | Fast for queue, lighter for background counts |
| WebSocket key | `type` field (not `event`) | Distinct from agent lifecycle events which use `event` field |
| Clear All sends rendered ids (#1017) | Client posts the ids it showed, not "cancel everything pending" | A sync-loop race can never cancel an item the operator never saw |
| Clear Resolved = `cleared_at` hide, NOT a DELETE (#1017) | UPDATE cleared_at on terminal rows; keep `responded` visible until acknowledged | A DELETE would be resurrected by the 5s sync loop — it re-creates any DB-missing item whose agent-file entry still says 'pending', which is always true for expired items (never written back before #1017) and for cancelled items whose flip hasn't propagated. Sync write-back also still has to deliver the operator's answer for `responded` rows. Actual deletion deferred to the retention sweep (#1142) |
| Respond race -> 409, not silent 200 (#1017) | DB `_status_conflict` marker surfaces concurrent cancel | The operator must know their answer was NOT recorded |
| Terminal write-back flips in place (#1017) | Never appends missing entries to the agent file | There is nothing to deliver for a cancelled/expired item; appending would resurrect noise. Flipping also prevents a stale 'pending' file entry from resurrecting the item once its row is eventually purged |

---

## File Inventory

### Backend Files

| File | Lines | Purpose |
|------|-------|---------|
| `src/backend/main.py` | 70, 82, 193-194, 254-258, 290-294, 357 | Router/service imports, WS injection, lifespan start/stop, router registration |
| `src/backend/routers/operator_queue.py` | 311 | REST API endpoints (8 endpoints incl. #1017 bulk-cancel/clear-resolved) |
| `src/backend/services/operator_queue_service/` | — | Background sync service (poll, create, write-back incl. #1017 terminal-status flips, restart resilience) |
| `src/backend/db/operator_queue.py` | 495 | Database operations class (15 methods incl. #1017 bulk_cancel_items/clear_resolved_items/get_terminal_items_for_agent) |
| `src/backend/db/schema.py` | 981-1005, 1313-1317 | Table definition (incl. #1017 `cleared_at`) + 5 indexes |
| `src/backend/db/migrations.py` | 2386-2402 | #1017 `operator_queue_cleared_at` migration (`_migrate_operator_queue_cleared_at`) |
| `src/backend/database.py` | 1940-1989 | Delegation methods (13 methods) |
| `tests/test_ops_clear_all.py` | -- | #1017 test suite (20 tests, 6 classes) |

### Agent Base Image Files

| File | Lines | Purpose |
|------|-------|---------|
| `docker/base-image/agent_server/routers/trinity.py` | 76-91 | Stale meta-prompt detection in `/api/trinity/inject` |
| `docker/base-image/agent_server/routers/files.py` | 358-360 | `write_file` endpoint creates parent directories automatically |

### Frontend Files

| File | Lines | Purpose |
|------|-------|---------|
| `src/frontend/src/views/Operations.vue` | -- | Main page with 5 tabs, `?tab=` deep linking, admin-gated Health tab, combined subtitle, refresh, container-level polling lifecycle (renamed from `OperatingRoom.vue`, #1109) |
| `src/frontend/src/components/MonitoringPanel.vue` | -- | Health tab content (extracted from deleted `views/Monitoring.vue`, #1109) |
| `src/frontend/src/components/ExecutionsPanel.vue` | -- | Executions tab content (extracted from deleted `views/Executions.vue`, #1109) |
| `src/frontend/src/stores/operatorQueue.js` | 239 | Pinia store for operator queue (state, getters, actions incl. #1017 bulkCancel/clearResolved, WS handler, 409 surfacing) |
| `src/frontend/src/stores/notifications.js` | 315 | Pinia store for notifications (filters, bulk actions, polling) |
| `src/frontend/src/components/operator/QueueCard.vue` | 257 | Expandable card with response controls |
| `src/frontend/src/components/operator/ResolvedCard.vue` | 82 | Compact resolved card (incl. #1017 Cancelled/Expired badge) |
| `src/frontend/src/components/operator/NotificationsPanel.vue` | 541 | Notifications tab -- filters, bulk actions, stats, notification list with expand/dismiss/acknowledge |
| `src/frontend/src/components/operator/QueueItemDetail.vue` | 286 | Full item detail panel |
| `src/frontend/src/components/NavBar.vue` | -- | Single "Operations" link + combined badge (2 stores), starts notification polling (#1109: replaced separate Health/Ops/Executions links + Executions running badge) |
| `src/frontend/src/router/index.js` | -- | `/operations` route registration + legacy redirects (`/operating-room`, `/monitoring`, `/executions`, `/events`) (#1109) |
| `src/frontend/src/utils/websocket.js` | 147-149 | Dispatch operator-queue WS events (incl. #1017 `operator_queue_cleared`) to the store |

**Deleted files** (consolidated into Operations, then subsequently removed):
- `src/frontend/src/views/Events.vue` -- Replaced by `NotificationsPanel.vue` in the Notifications tab
- `src/frontend/src/views/Alerts.vue` -- Replaced by `CostAlertsPanel.vue` in the Cost Alerts tab (tab itself later removed in PR #430)
- `src/frontend/src/components/operator/CostAlertsPanel.vue` -- Deleted in PR #430 (process engine deletion)
- `src/frontend/src/stores/alerts.js` -- Deleted in PR #430 (process engine deletion)
- `src/frontend/src/views/Monitoring.vue` -- Deleted in #1109; content extracted to `components/MonitoringPanel.vue` (Health tab)
- `src/frontend/src/views/Executions.vue` -- Deleted in #1109; content extracted to `components/ExecutionsPanel.vue` (Executions tab). `ExecutionDetail.vue` retained (`/agents/:name/executions/:executionId` unchanged)

---

## Not Yet Implemented

### Phase 5: MCP Tools & Polish
- [x] MCP read tools: `list_operator_queue`, `get_operator_queue_item` (#1101); respond (#1104, a person's key only since trinity-enterprise#611); the agent's own readback `get_my_ask` (#611); the native raise `ask_operator` (#611 PR B)
- [x] Batch cancel/clear ("Clear All", #1017); batch **respond** to multiple items still open
- [ ] Activity feed integration (log responses as activities)
- [ ] Sound/desktop notifications for critical items
- [ ] Keyboard shortcuts (j/k navigation, Enter to respond)

---

## Related Flows

- [Agent Notifications](agent-notifications.md) -- Backend notification system (NOTIF-001); UI now embedded as Notifications tab in Operating Room
- [Events Page](events-page.md) -- Former standalone Events page; **consolidated** into Operating Room Notifications tab (view now redirects)
- [Agent Terminal](agent-terminal.md) -- Direct agent interaction
- [MCP Orchestration](mcp-orchestration.md) -- Agent-to-agent communication tools

---

## Revision History

| Date | Change |
|------|--------|
| 2026-12-23 | trinity-enterprise#1630 + #1632 + #1670 — an approval is filed only for somebody who can answer it (`role_addressing.resolve_decider`: primary, owner, approvers, else refused); an ask the agent ends records whose turn it was (`operator_queue.ended_for`); an account with no email is never matched by its username, and `admin:<username>` / `account:<id>` name it on the row and to the observers. |
| 2026-12-14 | trinity-enterprise#1629 — the answer to an agent's `to: primary` approval is fenced to its snapshot when a seat provider chose the audience (raise-time `primary` / `owner` decider stamp, `_primary_seated` in `_seat_fenced`); re-addressing re-stamps; the refusal names the primary; questions, alerts, cancel and unstamped rows unchanged. |
| 2026-11-26 | trinity-enterprise#1367 — a re-raised alert keeps its age and its history: an agent's alert replacing its own pending alert carries `first_raised_at` + `raise_count` (migrations `operator_queue_raise_history` / `0127_operator_queue_raise_history`), oldest-first orders and the aging bound read the first raise, "raised N times · first raised …" on the card, and a repeat to the same people in the same room at no higher priority sends no `operator_queue_new` and posts no room line. Tests: `tests/unit/test_ent1367_reraised_alert.py`, `src/frontend/tests/unit/reraisedAlert.mount.spec.js`, `src/mcp-server/src/operator_queue.test.ts`. |
| 2026-11-04 | trinity-enterprise#1108 — the wake is ON by default: `operator_resume_enabled` tri-state (NULL platform default, 0 owner OFF, 1 owner ON), one-shot migration `operator_resume_default_on` + Alembic `0116` (never-toggled 0 → NULL; an audited latest-OFF stays 0), `register_agent_owner` passes NULL explicitly, the Settings row reads "Wakes when an ask ends: on/off", the platform prompt and `ask_operator` description tell the agent the answer wakes it. AC #4: `operator_queue.wake_state` (SQLite `operator_queue_wake_state` + Alembic `0117`) — `pending` when the answer wake found the agent stopped/missing or the dispatch raised before a turn, `woken` once a turn ran; `start_agent_internal` spawns `redispatch_pending_wakes` (once per pending ask, idempotent on the ask id); a turn that lists a pending answer in its Execution Context line marks it `woken` at its SUCCESS terminal (`note_carried_wakes` / `mark_carried_wakes`), never at compose time; a wake at capacity queues on the durable backlog (`queue_on_capacity=True`) and a `NO_TURN_ERROR_CODES` result stays `pending`; the receipt, `WorkspaceAsk` and the operator-queue allowlists carry `wake_state`; the inbox card says "Agent not yet woken". Expiry no longer dispatches a wake (`_wake_filer` returns on `expired`; copy, prompt and MCP description say so). `tests/unit/test_ent1108_wake_default.py`, `tests/unit/test_ent1108_deferred_wake.py`, `src/frontend/tests/unit/reliabilityPanelWakeStatus.spec.js`, `src/frontend/tests/unit/portalAskWakePending.mount.spec.js`. |
| 2026-11-02 | trinity-enterprise#1053 — the answer to a `to: approver` ask is fenced to the approver seat the same way (`_seat_fenced`, carve-out: an empty snapshot stays open); the refusal names the approver role (`_fenced_role_of`); cancel not narrowed. |
| 2026-11-01 | trinity-enterprise#1042 — the answer to an ask addressed to a canon role is fenced to the raise-time seat (`ask_service._seat_fenced` in `may_end`): 403 `not_addressee` with a role-labelled remedy at all three catch sites, admin may cancel but never answer, cancel not narrowed, kinds unchanged; `addressed_view` widened to the same predicate. |
| 2026-10-19 | #3302 — no queue count or list is a capped window: `utils/operatorQueueRead.js` (pending walked complete, ended window read after the pending section, null totals kept null); store counts in refs with explicit writers, single-flight reads with a write generation, counts-only refresh off Operations, NavBar count read on mount, agent-packed bulk-cancel batches; Operations subtitle states the Resolved window and a partial pending read; fleet-grid chips, `/m`, the agent Overview count and the permission-request match read the same way. Order pinned by `tests/unit/test_3302_queue_list_order.py` |
| 2026-10-19 | trinity-enterprise#780 — tests only: the agent's own readback refusing a row about a person (shipped with trinity-enterprise#751) is pinned through the real emitters for an agent key and the system key; every handler of the queue's routers is driven over those rows, and two censuses (every handler placed and consulting `is_about_a_person`; every read of a queue row in the backend, every accessor and ending observer classified) make the next door inherit the rule. |
| 2026-10-06 | trinity-enterprise#815 — a broad `list_operator_queue` is complete within its limit: an agent key is narrowed to `{self} ∪ agent_permissions` and a machine's about-a-person rows are excluded in SQL before `LIMIT`; `agent_names` narrows; the list returns `total`, `has_more`, `next_offset`, `next_cursor` (+ `warnings`); an opt-in keyset walk (`cursor=start`) never repeats or skips a row while the queue changes (watermark margin + a Redis priority snapshot for platform alerts; the commit-lag bound logged at error); `permissions?strict=true` for the MCP's fail-loud permit read. |
| 2026-10-05 | #3246 — platform alerts are conditions: one pending row per subject (updated in place, seen count, last seen), ended by the platform when the condition clears, a 14-day lifetime and a 7-day snooze. Four emitter families on the seam (headroom, skills adoption, system agent, circuit breaker); the rest follow in PR 2 (moved by #3254). Ending labels and the seen line on the queue surfaces. |
| 2026-10-14 | trinity-enterprise#901 — an agent withdraws one of its own pending asks: `withdraw_ask(request_id, reason)` / `POST …/operator-queue/{request_id}/withdraw` ends it `cancelled` by `agent` with the reason and no successor through the replace's CAS (no deadline clause); 404 `ask_not_found`, 409 `ask_ended`, 422 `invalid_reason`, 200 `replayed`; `agent_ending` (`replaced` \| `withdrawn`) derived once server-side on every projection; Workspace `ending_reason` for a withdraw only; Inbox "Withdrawn by the agent" history row; Operating Room card shows the reason; "Withdraw what is moot." in both prompt twins. No new revision. Tests: `tests/unit/test_ent901_withdraw_ask.py`, MCP `operator_queue.test.ts` + `access-wiring.test.ts`, frontend `operatorQueueWithdraw.spec.js`, `portalInboxWithdrawn.mount.spec.js`, `resolvedCardWithdrawn.spec.js`. |
| 2026-10-05 | #3247 — an agent replaces one of its own pending asks: `ask_operator(replaces=<request_id>)` ends the predecessor (`cancelled` / `disposed_by='agent'` / `disposition_reason='replaced'`) and creates the successor in ONE locked compare-and-set transaction; two nullable link columns (`replaces` on the successor, `replaced_by` on the predecessor; SQLite `operator_queue_replace`, Alembic `0097_operator_queue_replace`); 409 `replaces_ended` (a person answered first — the answer stands; past its deadline it is expired in the same transaction, then refused), 409 `already_pending` (the same `proposal` is already pending and not replaced), 422 `invalid_replaces`; no wake for the replaced ask; a `Pending asks` line in every composed turn's Execution Context (push and pull); Operations, `/m` and the Workspace read "Replaced by the agent" and name the other ask by `request_id` in a badge — no deep link to a single item. Tests: `tests/unit/test_3247_replace_ask.py`, `src/frontend/tests/unit/operatorQueueReplace.spec.js`, `src/frontend/tests/unit/workspaceReplacedAsk.mount.spec.js`. |
| 2026-10-05 | #3243 — atomic asks: hard caps on agent asks (≤5 options excluding `(something else)`, ≤60 characters each, chip lookalikes refused, agent titles ≤120), refused by name on the native raise after the replay (`too_many_options`, `option_too_long`, `invalid_options`, `title_too_long`) and held on the file path with the offending ids on `platform.ingestion` (no flood alert); five authoring rules in the `ask_operator` description, three prompt lines pointing at it; no schema change |
| 2026-10-05 | #3242 — approvals get one sanctioned off-menu answer: the reserved `(something else)` decision with the person's instruction in `response_text`, accepted by the sink on any approval and refused by name elsewhere (`instruction_required`, `reserved_value`, `not_off_menu`, `invalid_options` at raise); a Something else chip on the desktop card and detail, `/m` and the Workspace, hidden on gate approvals on every surface (`decided_by_options` on the Workspace projection); resolved views read "Something else"; the resume frame and the contract text name the value; no schema change |
| 2026-09-29 | trinity-enterprise#715 — the reads stop handing a person's email to a machine key: the get/list routes give non-person principals the `_MACHINE_ROW_FIELDS` allowlist (no `responded_by_*`, `addressed_to_email` on any row, `disposed_by_email`, `resolved_to`); the platform's heads-ups about a person (ent#499 problem report, ent#308 inbox collision) are skipped for machines (404 on the item route) and `portal-inbox-collision-` is a reserved prefix, so the collision alert never reaches the agent's file or its resume turn; the file write-back no longer writes `responded_by` (both paths; the prompt now says `response`, `response_text` and `responded_at`); the clear-resolved `/ws` trigger is the count only. Tests: `tests/unit/test_ent715_queue_person_fields.py`. |
| 2026-09-28 | trinity-enterprise#611 PR B, review round — the platform-reserved `gate-` prefix (required for a gate raise, refused for an agent's; gate rows never wake the agent), `raised_by` on the receipt, a provider's empty `primary` answer goes to the operators (ent#606), the rate check before any database read, a file entry racing the native insert replays instead of a 500, and `get_my_ask` names the predecessor by `request_id`. The `proposal` is rendered on every card that offers the decision (Operations, `/m`, the Workspace) and kept on the Resolved tab. Second pass: the gate row's receipt promises no wake, the channel goes with the raiser, a gate raise never replays a non-gate row (409), and the re-ask guard and link stay with their raiser. |
| 2026-09-25 | trinity-enterprise#611 PR B — agents raise asks natively: `POST /api/agents/{name}/operator-queue` + MCP `ask_operator` (self-acting) into `ask_service.raise_ask` (named 422s, replay-first receipts with `differs`, the 15-minute deadline floor, `supersedes_expired` + `reask_requires_link`, role addressing through an optional provider, the #1632 rate buckets, an atomic per-agent depth cap); native rows outside the file contract; the poller skips re-used native ids, counts only inserted rows and logs the file's deprecation; the prompt leads with `ask_operator`; re-ask badges on the cards |
| 2026-09-25 | trinity-enterprise#611 PR A — endings: one transition sink (`services/ask_service.py`) for every way an ask ends; the endings ledger (migration `operator_queue_ask_object` / Alembic `0076`, twelve nullable columns incl. PR B's); person-only endings (403 `person_required`); 409 `expired` for a late answer; cancel audited/raced/woken like respond with an optional reason; bulk returns its `batch_id` and audits the winners; expiry through the sink with the rider; the ent#329 wake on any ending (trigger `operator_ending`, one per agent per event, opted-in running agents only); the agent's own readback (REST + MCP `get_my_ask`) and the Execution Context "Ended asks" line; person fields withheld from machine keys; surfaces show who + when (ResolvedCard, `/m` strip, Workspace ended asks for 7 days); list ordered by ending time. Tests: `tests/unit/test_ent611_ask_endings.py`, re-pinned G2 / #2376 / ent#430 / ent#499 / #2048 guards, `operatorQueueEnding.spec.js`, `portalAskEndings.spec.js`, `mobileAdminRecentlyEnded.spec.js`, MCP `operator_queue.test.ts` + `access-wiring.test.ts`. |
| 2026-09-14 | #2744 the legacy skills-library adoption refusal is bounded by its CLASS. `skill_service._adopt_legacy_clone` runs as the first statement of every `sync_library()`, so an install past migration whose `skills_library_url` matches no configured source filed a fresh `priority:"high"`, `expires_at:None` item on every sync — 17 permanent, operator-unclearable rows (~17% of everything pending) on the reporting install, 288/day at the ent#236 auto-sync floor, because the TIMESTAMPED `request_id` defeats `create_item`'s `(agent_name, request_id)` ON CONFLICT DO NOTHING by construction. The terminal *"already has sources"* branch — the designed resting state of a migrated install, not a failure — now emits at `low` + `logger.info` with a STABLE `skills-legacy-adoption-refused-{sha256(url.strip())[:12]}` id, so N syncs collapse to one row per refused URL and, since that conflict target ignores `status`, an operator's dismissal sticks (cancel rather than acknowledge: Acknowledge writes `responded`, which Clear All deliberately excludes and nothing will ever deliver for a container-less `_skills-sync`). A different refused URL still raises its own item. Shaped as a keyword-only `steady_state` flag on the one emitter (one #1677 `_ALLOWED_CALLERS` key; the `False` default leaves the two actionable call sites unchanged lines, which is the AC-4 proof). `skills-legacy-adoption-` joins `_RESERVED_ID_PREFIXES` — a URL-derived id is guessable, and the same tuple drives `is_platform_minted`, gating the ent#499 responded write-back and the ent#329 respond→resume dispatch. The echoed URL is `strip_url_credentials`-scrubbed: `EmbeddedCredentialError` is a `ValueError`, so the validation-reject branch is exactly the one a PAT-bearing URL reaches, and the raw value had been landing at ERROR in the Vector-captured log and durably in `operator_queue.context` (Invariant #12). The #1677 justification's "admin-driven sync cadence" is corrected. No schema change (#1631 shipped `request_id`) ⇒ Invariant #9 not triggered. Pre-existing rows are not retro-cleaned — `POST /api/operator-queue/bulk-cancel` is the zero-code remedy. Tests: `tests/unit/test_2744_skills_adoption_alert_idempotency.py`. |
| 2026-09-07 | #2529 second budgeted emitter: `git_service._emit_gitignore_untracked_alert` — the per-Push `.gitignore` sweep files a `gitignore_untracked` entry naming what it untracked (both confirmed field incidents were unattended 15-minute cycles that surfaced two months late, so the session-bound surfaces — API response, MCP result, toast, commit message — could not have caught them). Classified as agent-INFLUENCEABLE rather than platform-only, so it routes through `create_bounded_alert`: `sync_to_github` is reachable from the `git_sync` MCP tool an agent-scoped key may call on itself, and a `git add -f <ignored>` + sync loop yields a fresh removed set each time against a timestamped, non-idempotent id. Its `git_bloat`/`sync_failing` siblings stay direct because their cadence is the 60-second poller's — the influence-not-location distinction, applied. `_BUDGETED_ALERT_TYPES` gains `gitignore_untracked`; `_RESERVED_ID_PREFIXES` gains `gitignore-untracked-` so an agent cannot pre-create the id and suppress its own alert through the sink's on-conflict dedup (the C2 class). Tests: `tests/unit/test_2529_gitignore_precedence.py`. Since #3254 the entry reports through `platform_alerts.observe`, which applies the same budget, keyed by a digest of the change set. |
| 2026-08-13 | #1677 platform-emitter budget: the #1632 platform exemption split by *influence* — platform-only emitters stay direct/unthrottled; the agent-influenceable `_alert_skill_not_found` (#1410; distinct unknown slash-commands defeated its per-command dedup at $0/turn) now routes through `operator_queue_service.create_bounded_alert`, a per-(agent, registered-type) pending-DEPTH budget (`OPERATOR_ALERT_MAX_PENDING_PER_TYPE`=5, DB-measured; `_BUDGETED_ALERT_TYPES` frozenset; fail-closed on every arm; the paired notification gated on the same bool; command truncated ~200 chars on every echo). At the cap: one cooldown-gated episode alert with deterministic reserved id `alert-budget-{agent}-{type}-b{bucket}` (DB on-conflict = cross-worker dedup; no `held`, no command text). `count_pending_for_agent` gained an optional `item_type` (query-only — no migration); `create_item` belts the derived `execution_id` COLUMN (non-str/>512 → None). AST caller-parity guard `tests/unit/test_1677_operator_alert_emitters.py` forces classification of every `create_operator_queue_item` call site (`_ALLOWED_CALLERS` = the living inventory; OSS-scoped). Tests: `tests/unit/test_1677_operator_alert_budget.py`. Closes the platform-emitter residual named on the #1081 pull-default-ON gate list. Since #3254 the budgeted emitters and the episode report through `platform_alerts.observe`, which applies the same budget; `create_bounded_alert` is a thin delegate of it, and the episode's subject is `alert_budget:<type>`. |
| 2026-06-11 | #1017 "Clear All": per-tab bulk clear on the operator tabs (Needs Response -> `POST /api/operator-queue/bulk-cancel` `{ids}` (deduped order-preserving for an honest `skipped` count); Resolved -> `POST /api/operator-queue/clear-resolved` `{agent_name?}`; Notifications -> existing `POST /api/notifications/dismiss-all`). Clear-resolved **hides** terminal rows (new `cleared_at` column, migration `operator_queue_cleared_at`) instead of hard-deleting — a DELETE would be resurrected by the 5s sync loop (it re-creates DB-missing items whose file entry still says 'pending'); actual deletion deferred to the retention sweep (#1142). `list_items` gained `include_cleared=False`; `get_item` and the sync accessors never filter on `cleared_at`. Both new endpoints are audit-logged and broadcast one `operator_queue_cleared` WS event (`scope: pending\|resolved`). Tri-state accessible-agent scoping (None=admin, empty set=no-op) pushed into the DB layer. Respond/cancel race fixed: `respond_to_item` returns `_status_conflict` when the item left 'pending', router 409s instead of a silent 200; store surfaces a user-visible error. Sync service now also fetches recently-terminal items (`get_operator_queue_terminal_for_agent` — cancelled+expired, 168h created_at window) and flips still-'pending' agent-file entries to their terminal status in place (never appends). Frontend: Clear All button (`data-testid ops-clear-all`) + ConfirmDialog with blast-radius copy in `Operations.vue`; `resolvedItems` now includes cancelled/expired; `ResolvedCard.vue` Cancelled/Expired badge; `websocket.js` routes `operator_queue_cleared`. Tests: `tests/test_ops_clear_all.py` (20 tests). |
| 2026-06-09 | #1109 frontend IA refactor: "Operating Room" -> **Operations**. `OperatingRoom.vue` -> `Operations.vue`, route `/operating-room` -> `/operations` (name `Operations`). Tabs 3 -> 5 (added Health + Executions; `VALID_TABS = ['needs-response','notifications','health','executions','resolved']`). Health renders new `MonitoringPanel.vue` (from deleted `views/Monitoring.vue`), admin-tab-gated. Executions renders new `ExecutionsPanel.vue` (from deleted `views/Executions.vue`); `ExecutionDetail.vue` unchanged. Tabs toggle via `v-if` for polling teardown; operator-queue polling + `fetchAgents()` stay container-level. NavBar collapsed Health/Ops/Executions links into one "Operations" link with the existing combined badge; removed the separate Executions running-count badge. Legacy redirects added: `/operating-room` (function form, preserves `?tab=`), `/monitoring`->`?tab=health`, `/executions`->`?tab=executions`, `/events`->`?tab=notifications`. No backend changes. |
| 2026-03-08 | Consolidated Events page and Cost Alerts page into Operating Room as tabs. Added NotificationsPanel.vue, CostAlertsPanel.vue. Removed NavBar bell icons. Combined Ops badge count. Old routes redirect. |
| 2026-03-08 | Restart-resilient sync, refresh button, stale prompt detection |
| 2026-03-07 | Initial implementation (Phases 1-4): backend, sync service, frontend, meta-prompt |
