# Feature Flow: Dashboard Grid View (magnetic tile canvas)

> **Last Updated**: 2026-09-07 (trinity-enterprise#413: layout / tile prefs / org toggles are the user's server record)
> **Status**: Implemented — third dashboard mode, not default
> **Issue**: trinity-enterprise#47 (design of record embedded in the issue)
> **Requirements**: `docs/memory/requirements/core-agent.md` §9.8, §9.12 (info tiles)

## Overview

One of the Dashboard's three view modes alongside **Timeline** (waterfall
activity) and **List** (the retired Agents page consolidated in
trinity-enterprise#260 — see
[dashboard-list-view.md](dashboard-list-view.md)). The legacy **Graph** mode
(Vue Flow topology) was decommissioned in #1689. Grid is a **magnetic tile
canvas**: richer 384×216 landscape agent tiles
that snap to a sparse, **unbounded** integer lattice (negative coordinates
included) the operator arranges freely — islands, gaps, parked loners — with
iPhone-style drag and live snap preview, on a pan/zoom dotted-canvas.

- Mode toggle: `Timeline / Grid / List` in the Dashboard header; selection
  persists to `localStorage['trinity-dashboard-view']`. **Grid is the first
  view** for a person with no saved preference (trinity-enterprise#1357 —
  `viewModes.js::initialViewMode`, nothing written on open); a saved mode always
  wins, and a stale one — `'graph'`, or `'list'` on an older bundle — still
  degrades to Timeline. Since #2536 the toggle is the LAST header
  control (position pinned across modes and the history spinner — in a
  right-anchored flex row a child's x depends only on the siblings to its
  right, so with none it cannot move; Tidy up / Reset sit immediately to its
  left) and `v` cycles Timeline → Grid → List through the `/` hotkey's guard
  ladder; the mode list is `utils/viewModes.js` (one home).
- **No Vue Flow dependency** in this mode. The only backend surface is the per-user preferences record (ent#413, below).

## Components & Data Flow

```
views/Dashboard.vue          mode toggle, grid pane (v-if), Tidy up / Reset pills,
  │                          "N working now" header stat, empty/error/skeleton states,
  │                          `v` hotkey (shares the `/` guard ladder, #2536)
  ├─ components/FleetGrid.vue    pan/zoom viewport, lattice, drag physics, sockets,
  │    │                         cell shading, keyboard reorder, zoom controls + legend,
  │    │                         viewport culling, shared 1s tick for tile timers
  │    └─ components/AgentTile.vue   five-zone tile (see below); composes
  │           AgentAvatar / RuntimeBadge / RunningStateToggle / AutonomyToggle
  ├─ stores/userPreferences.js  per-user UI preference sync engine (ent#413):
  │                          one GET, debounced conditional PUT per key, DELETE
  ├─ stores/fleetGrid.js     per-user layout (server record + per-user cache, self-healing),
  │                          lazy analytics hydration queue (concurrency 4,
  │                          stale-while-revalidate over executions-store cache),
  │                          batch chip data (sync-health + operator-queue pending)
  │                          on a 60s visibility-aware poll, active only while mounted
  ├─ stores/network.js       agents list, contextStats / executionStats / slotStats
  │                          (15s shared poll), NEW: viewMode ('grid'|'timeline'; graph decommissioned #1689),
  │                          circuitBreakers map, WS-driven workingState map
  ├─ stores/executions.js    fetchAgentAnalytics(name, '14d') — existing
  │                          `${name}:${window}` cache (#1107)
  └─ utils/gridLayout.js     pure lattice math: cell geometry, spiral
                             nearest-free-cell, normalize (self-healing), tidy, bbox
```

### Data sources (all existing)

| Tile element | Source |
|---|---|
| Identity, status, runtime, repo, autonomy | `GET /api/agents` (network store) |
| Activity·14d chart + Context·7d chart | `GET /api/agents/{name}/analytics?window=14d` (#1107) — one fetch feeds both; last 7 timeline entries drive the context line |
| Live context %, Active/Idle/Offline | fleet `GET /api/agents/context-stats` (15s poll) |
| Success meter, tasks/cost/last-run, schedules chip | fleet `GET /api/agents/execution-stats` (15s poll) |
| ⚡ circuit open chip | `GET /api/agents/slots` → `circuit_breakers` map (#526) |
| ⟳ sync chip — `↑ahead ↓behind · N dirty · pushed <age> ago`, kind from the backend `state` (red crit / yellow warn / green calm, none for unknown), reason — recommendation on hover (`utils/syncSummary.js::syncChip`, ent#707; replaced the `sync failing ×N` and `git ✓` chips) | `GET /api/agents/sync-health` (#389, batch) |
| ⚠ needs response / approval pending chip | `GET /api/operator-queue?status=pending` (batch, grouped per agent) — every pending ask, walked past the first 500-row page (`utils/operatorQueueRead.js::readPendingQueue`, #3302); a read that cannot finish keeps the last complete map for 5 minutes, then shows the partial one, and overlapping triggers share one read |
| ▶ working + elapsed timer | WS `agent_activity` events → `workingState` map, reconciled by the context-stats poll; fallback `activityState === 'active'` |

### Identity zone — the label leads, the slug follows (#2358)

`.t-name` renders `agentNameParts(agent).primary` (the display label when there
is one, else the slug). When a distinct label hides the slug, the ALREADY
always-rendered `.t-repo` meta line leads with it —
`<code class="t-slug nodrag">` + a `·` separator, then the existing
`owner/repo` (or `Local agent`) segment. The tile therefore gains **no third
identity line**: `.gtile` is `justify-content: space-between` inside a fixed
384×216 cell, so a third line only on labelled tiles would compress their zone
rhythm and squeeze the charts on those tiles alone.

Three details are load-bearing. `.t-slug` carries its own
`nowrap/overflow/text-overflow` (the `.t-repo span` ellipsis rule targets `span`
only) plus `flex: none; max-width: 55%`, so a long slug ellipsizes instead of
painting over the repo text. It is `user-select: all` + `cursor: text` against
the tile root's `user-select: none`, so the identity stays copyable in one
click (§1.3.1 FR-4 says visible **and** copyable). And it is `nodrag`, because
`FleetGrid.onTilePointerDown` bails on `.closest('.nodrag')` — without it a
click would start a tile drag rather than selecting. **By design the slug does
not navigate**: it is a copy affordance; navigation stays on `.t-name` and the
Details button. Ink is `var(--gv-muted)`, the same token as the repo text it
sits beside — no new `--gv-*` var.

**Nameline badge order:** `.t-name` · runtime icon · **readiness** · SYSTEM /
SKILL RUNNER. The readiness badge (trinity-enterprise#527 rider) is a `BaseBadge`
(`flex-none`) that renders only for a stamped role companion, from the same
`utils/readinessBadge.js` predicate as the agents list; its calibrating tooltip
names a paused brief only when the row's `brief_held` is true.

### Trigger-bucket collapse (tile scale)

The backend's #1107 buckets collapse to three groups: **Scheduled** ←
Scheduled · **Manual·MCP** ← Chat/Tasks, MCP, Loops, Agent-to-agent, Other ·
**External** ← Channels, Public, Voice. A board-level legend (bottom-right;
on a phone a row of its own, see [The corner at phone width](#the-corner-at-phone-width))
explains the colors once — never repeated per tile.

## Layout model

- **The automatic board (trinity-enterprise#1416)**: on a **fresh install**
  (first-run state `fresh_install`, the persisted `chief_of_staff_fresh`
  verdict) with nothing saved for the user (no server record, no per-user
  cache), `fleetGrid.syncLayout(…, arrange)` shows `utils/gridOrg.js::firstLoadLayout` — info tiles in one row
  directly above the agents (row −1), the core agents' department block first
  (the Chief of Staff with the Company Brain directly below, under
  `dept-headquarters`, so the `reports-to-corbin` line is one short straight
  arrow down the gap — side by side, #2066 routing drew a loop), other
  departments, then agents in no department (a newly built agent lands beside
  the pair), one empty column, then the system agent. It is recomputed on every
  reconcile and **persists nothing** (`layoutIsAuto`), so a reconcile never
  passes for a person's layout; FleetGrid keeps it fitted to the canvas (agent
  arrivals, assistant panel open/close) until the person pans or zooms, with
  `firstLoadFit`: the WHOLE board (every tile, the core group, other agents, the
  system agent) framed inside the canvas at the largest zoom at which no card
  sits under a canvas overlay — corners, not bands: org toolbar + Tiles button
  top-right, zoom controls + readout bottom-left, legend bottom-right (below
  768 px: zoom controls top-left, legend on its own row, `{ phone: true }`); FleetGrid
  measures them, `firstViewObstacles` gives their CSS positions where nothing can
  be measured — placed as near the top-left as that allows. `firstLoadBoard`
  picks the tile shape per canvas: one row while it frames at
  `FIRST_VIEW_MIN_ZOOM` (70%) or more, else two to a row (`tileCols: 2`) when
  that frames larger; the shape follows canvas resizes (assistant open/close)
  until the person pans or zooms. Measured on a real run: 1440x900 78% one row /
  74% two rows of two, 1280x800 68% one row / 62% two rows of two (assistant
  closed / open). The core order is `utils/firstSession.js::coreAgentOrder`
  (the known seeded names, Chief of Staff first, then any the server adds),
  never only the core agents the first-run read saw: that read can land while
  the seed pass is still creating them. The
  first gesture (`_persist()`: drag, tidy, group, block move) saves the board,
  and from then on the saved layout wins and newcomers are placed by
  `normalizeLayout` as before. A record already on the server or in the
  per-user cache is never re-arranged. An **existing** install with nothing
  saved (a new teammate, a new browser) keeps the old `defaultLayout`
  placement. FleetGrid reads the first-run state itself on mount; until it
  lands an unsaved board is held (`arrange` returns `null`: nothing placed,
  nothing saved), so the old default is never written over a fresh install
  before it can be told apart. **Not known is never "existing"**: when the
  read fails, errors or times out, or answers `fresh_install: null` (the
  backend has not recorded the verdict yet, or cannot read it; its error
  fallback answers `null` too), the board shows the old placement through
  `fleetGrid.defaultArrangement` but stays automatic — nothing saved — and
  `firstRun.ensureInstallKind()` asks again on a backing-off schedule
  (`INSTALL_KIND_RETRY_MS`, 2 s / 6 s / 18 s; the retry writes only
  `freshInstall` + `coreAgents`). A known answer re-arranges an untouched
  board: fresh → the first-load arrangement; existing → the old placement,
  saved then. A person's move saves at any point.
- Layout = per-user map `agent|widget:* → {c, r}`. **Since trinity-enterprise#413
  the record of truth is the SERVER** — `user_ui_preferences` key `grid_layout`
  (the Tiles ▾ override map is `grid_widgets`, the org Zones/Lines toggles
  `grid_org`), read in one `GET /api/users/me/preferences`, written by a
  trailing-debounced (800 ms) conditional `PUT /api/users/me/preferences/{key}`,
  cleared by `DELETE`. The same user gets their board on any browser; two users
  on one browser never see each other's. OSS-core by explicit decision.
- **A department with a lead (trinity-enterprise#1446)**: in `firstLoadLayout`, a
  non-core department with one member the others report to (`groupLead`: reported
  to by a member, reporting to none) puts that lead alone on the block's top row.
- **The org chart (trinity-enterprise#1453)** — `utils/gridOrg.js`
  `orgChartLayout` / `orgChartBoard`. For a Grid nobody arranged whose roster has
  a department beside the core one (`hasOwnDepartment`: a built system template,
  tagged by the instance's builder with `dept-<department>` and
  `reports-to-<agent that hands it work>`, else `reports-to-<Chief of Staff>`),
  FleetGrid's `arrangeFirstLoad` uses `orgChartBoard` instead of `firstLoadBoard`.
  The tree (`orgTree`): one parent per agent (its first `reports-to-*` present on
  the roster; a loop is cut where it closes); the Chief of Staff (`core[0]`) on
  top with the Company Brain (`core[1]`) straight under it, in the middle of the
  Chief's row, so that line is a straight drop (a same-row line is a loop since
  #2066); each parent over the middle of its children (the left of the middle
  two); siblings in department groups (larger first), so a department is never
  split; with no Chief, the agents that report to nobody present form the top
  row. Agents with no line at all stand in rows under the tree (as wide as the
  tree, four at least), one block per department (`placeLoners`): a free column
  between groups, a department that already has a frame in the tree under that
  frame, and no frame stretched over an agent of another department or of none
  (a zone is the hull of all its members, tree included); the info tiles and the system agent one row below
  everything, so `firstLoadView` frames the people. A department whose reports
  are all leaves may wrap (`wraps[<parent>|<dept>]` columns); `orgChartBoard`
  tries every wrap and the mirrored department order, and keeps the one that
  reads at `FIRST_VIEW_MIN_ZOOM` with the fewest leaves past a group's first row
  (each such line runs down the gap beside the column, crossing no tile), else
  the largest. Without a canvas: the tree with no wraps. Measured in Chromium at
  1440x900 with the `agency` tags (nine cards): 71.5% with the assistant closed
  (1377x789), 59.5% open (1041x789); `professional-services` 79.5% / 71.5%.
  **"Arrange as org chart"** (`Dashboard.vue`, beside Tidy up, Grid mode only)
  calls `FleetGrid.arrangeOrgChart()`: the same board for the current roster and
  canvas, through `gridStore.applyLayout` (saved as the person's `grid_layout`),
  then framed like the first load. The column board of #1446 is gone.
- **Persistence layering** (`stores/userPreferences.js` is the sync engine —
  one home for "this UI state belongs to the user, not the browser"; the grid
  store is its first consumer and every other per-user localStorage key
  migrates by consuming it, never by re-implementing it):
  - **Browser cache, per user**: `localStorage[<key>:<principalId>]`
    (`utils/gridStorageKeys.js::userScopedKey`). `principalId` is the JWT
    `sub` (`stores/auth.js` getter) — the username on every login path and
    available synchronously from the stored token, unlike `user.username`,
    which is absent until `/api/users/me` lands. It gives the first paint a
    layout before the GET answers (the #47 performance contract is unchanged)
    and keeps the grid editable when the server cannot be reached.
  - **Load order per blob**: server record → per-user cache → legacy
    browser-global blob (`trinity-grid-layout-v2`, then `-v1`; `-widgets-v1`;
    `-org-v1`) → default. A legacy blob is ADOPTED once into the server record
    by the **first** identity to sign in after the upgrade
    (`trinity-grid-legacy-adopted-by` marker) — everyone after starts from the
    default rather than inheriting someone else's board — and the legacy key
    is left in place so a downgrade is not a data-loss event.
  - **Adoption wins**: `syncLayout` overlays the in-memory `layout` over
    `_savedRaw`, so when the server record lands the store sets
    `layout = {}` before replacing `_savedRaw` and bumping `layoutGeneration`,
    which `FleetGrid.vue` watches to re-run the reconcile. Order is widgets →
    org → layout, then one bump, so the `activeWidgetKeys` re-sync sees the
    adopted map. A gesture the user made in this tab before the GET landed is
    NOT overwritten — its pending write pushes the local state instead.
  - **No write is unconditional**: nothing leaves before the initial GET
    settles, and every PUT carries `base_updated_at` — `null` = insert-only
    (409 if a row exists), a string = compare-and-set. A **409 is
    origin-aware**: a write born from a user gesture re-PUTs once with the new
    base (this tab's edit wins — last-write-wins per user), a write born from
    a reconcile (`syncLayout` on a roster change) adopts the server record and
    does not retry — that is exactly the stale tab the base exists to stop.
    One retry per write; no loop.
  - **Identity change** (logout → another login without a reload —
    `auth.logout()` does not reset Pinia): both stores watch `principalId`
    with `flush: 'sync'`; the engine cancels timers and drops its queue,
    every queued write is tagged with the identity it was made under and
    discarded on mismatch, and the grid store wipes its in-memory blobs. Never
    flushed on identity change.
  - **Tab going away**: `FleetGrid.vue` listens to `pagehide` (its own
    listener — `stopPolling` tears down the store's visibility hook) and
    `flushPending()` sends the debounced writes via `fetch(..., { keepalive })`
    with the bearer header — the same documented raw-`fetch` exception
    `streamPortalExecution` makes; an XHR is killed on tab discard and
    `sendBeacon` cannot carry the header.
  - **Honest fallback**: a failed load or save keeps the grid working from
    the cache; the store exposes `layoutSource` (`pending|server|local|default`)
    and `persistNotice` (a sentence naming the HTTP status or "network error"),
    rendered as a dismissable `role="status"` notice on the canvas
    (`.gv-orgtoast.gv-persist`). A 401 is a logout, never "unreachable".
  - **Reset** clears the caller's per-user cache + the legacy generations
    (or the next load adopts the stale blob straight back in, ent#325),
    `DELETE`s the caller's server key, and the reconcile that follows
    re-persists the default insert-only. "Reset tiles" writes an explicit
    `{}` cache rather than removing the key, for the same reason.
  - Stale agent names are NOT pruned client-side (filtered ≠ deleted from
    the client's view); the value is size-capped server-side (256 KiB).
  - Pinned by `tests/unit/fleetGridServerPersist.spec.js` (store contract),
    `tests/unit/test_ent413_user_ui_preferences.py` (backend), and the e2e
    grid specs, which clear the per-user cache + legacy keys and DELETE the
    three server keys through `e2e/helpers/grid-prefs.js`; the new
    server-restore case drags, wipes the browser copy, reloads and polls for
    the re-sync.
- **Self-healing** (`normalizeLayout`): new agents take the first free cell
  near the origin (spiral search); deleted agents leave their gap; an invalid
  or colliding saved position resolves to the nearest free cell.
- **Filters never destroy layout**: persisting merges the active layout over
  the full saved map, so agents hidden by an owner/tag filter keep their
  saved cells (filtering is indistinguishable from deletion client-side, so
  absence is never treated as deletion). The `/` type-to-filter (ent#261)
  rides this same absence-as-filtering path: matching tiles stay at their
  lattice cells (gaps preserved — no tidy/re-layout on filter), and a
  zero-match keeps FleetGrid mounted under the chassis query-empty overlay,
  so pan/zoom and layout state survive transient zero-matches while typing.
- **Tidy up** compacts row-by-row (3 columns) preserving reading order,
  anchored at the layout's own top-left, clamped to the coordinate bound.
  **Reset** restores the deterministic default (system agent first,
  reading-order grid) and drops stale saved entries.

## The corner at phone width

Below 768 px the bottom-left of the screen belongs to the app's own corner
element: the assistant's button (56 px, fixed) where the assistant is offered,
the getting-started card (`Dashboard.vue`, floating over all three views)
where it is not. The Grid's controls leave it (#5126):

| Element | From 768 px | Below 768 px |
|---|---|---|
| Zoom buttons, readout | bottom-left, readout beside | top-left, readout under |
| Legend | bottom-right, clear of the help button | its own row, 88 px up, wraps |
| Top banners (no departments, assign mode, pair arriving) | top-centre, one line | under the zoom column and readout, wrap |
| Getting-started card | Grid: 112 px up, above the zoom buttons; List and Timeline: 12 px | 12 px, drawn above the Grid's controls |
| "Show the example agents" | Grid: 88 px up, above the legend; List and Timeline: 12 px | 12 px, bounded short of the assistant's button |
| Assistant's first-visit greeting | by the top bar | on the Grid above the legend's row, elsewhere above its button |

- **One answer, two consumers.** `FleetGrid` asks `matchMedia(GRID_PHONE_QUERY)`
  (`not all and (min-width: 768px)`, Tailwind's `max-md:`; the window, never the
  canvas, which is also narrow beside an open assistant panel) and that one
  `phone` ref puts `gv-phone` plus the positions (`--phone-*`, from
  `PHONE_CORNER` in `utils/gridOrg.js`) on the canvas root and picks
  `firstViewObstacles(vw, vh, { phone })`. The scoped CSS draws from the
  variables, so the drawn positions and the first-view fit cannot disagree.
  `--phone-*` are places, not theme tokens: `--gv-*` stays the theme cascade.
- **The greeting.** The Dashboard sets `assistantStore.peekLift`
  (`PHONE_GREETING_BOTTOM`: the legend's row with the legend wrapped to two
  rows, plus a gap) while the view is Grid and clears it on leaving; keyed on
  the view, not on the Grid having drawn. `AssistantWidget` reads it through
  one `bottom` utility, so `md:bottom-auto` still wins from 768 px.
- **List and Timeline.** The card floats over their bottom-left too. The
  Dashboard measures it (`ResizeObserver`) and sets `--pane-end-room` on its
  column; each pane ends its scroll content with a spacer of that height
  (`md:hidden`), so the last rows scroll out from under the card, collapsed or
  expanded.
- **Not arranged:** screens shorter than 560 px at 390 px wide (the greeting
  covers "Zoom out" and "Fit view" until dismissed; the zoom percentage is
  clear of it from 590 px), the expanded getting-started card (it covers most
  of the legend), phones narrower than 355 px (the org toolbar reaches the
  zoom column), landscape phones. "Fit view", Tidy up and Reset centre the
  board without regard to the controls, as before.

Specs: `gridPhoneCorner5126.spec.js` (the boxes at both widths),
`fleetGridPhoneCorner5126.mount.spec.js`, `dashboardCorner5126.mount.spec.js`,
`paneEndRoom5126.mount.spec.js`, `assistantWidget.mount.spec.js` (the
greeting), and the phone cases in `e2e/dashboard-grid-view.spec.js`.

## Interaction constants (design of record)

Cell 384×216, gaps 34/18 (column gap exceeds the 26px avatar overhang);
zoom 0.25–1.6× around the cursor; drag follows 1:1 (screen deltas ÷ zoom)
with ±3° velocity tilt; displace/reflow 280ms `cubic-bezier(.3,.7,.25,1)`;
overshoot snap 420ms `cubic-bezier(.22,1.35,.32,1)`; lock-ring pulse 450ms.
Drop on an occupied cell **swaps** (live preview while hovering; a swap never
disturbs a third tile). Keyboard: focused tile moves with arrow keys (through
a neighbor = swap). `prefers-reduced-motion` disables tilt/spring/pulse —
drops become instant placement. Multi-touch is discriminated by pointer id
(one drag at a time; a second touch cannot start a pan mid-drag).

## Performance contract (#47 acceptance criteria)

1. **Non-blocking first paint** — tiles render immediately from the agents
   list the Dashboard already holds; the chart zones show the scanline
   loading motion while analytics stream in (see "Chart loading motion"
   below). Nothing awaits the full set.
2. **Lazy, capped hydration** — a tile asks the fleetGrid store to hydrate
   only when near the viewport (culled tiles render a light placeholder and
   fetch nothing); fetches run through a 4-slot queue into the executions
   store's `(agent, window)` cache; stale entries (>5 min) serve instantly
   and refresh in the background.
3. **Batch endpoints over per-agent loops** for chip data; the 60s poll is
   visibility-aware (skips when `document.hidden`) and tears down when the
   Grid unmounts (mode switch is `v-if`).

## Chart loading motion (trinity-enterprise#245)

The tile's two chart zones use **`components/ScanlineReveal.vue`** — the
app's default data-loading motion (design-system.md §6: beam sweep while
loading, one 550ms `clip-path` wipe-in when data arrives) — instead of the
retired flat pulse skeleton. This is the **reference adoption** of the
primitive; new data-loading surfaces reach for it rather than inventing
spinners/skeletons (fleet-wide adoption pass: trinity-enterprise#253).

- One `ScanlineReveal` per chart box, both driven by a single
  `chartsLoading = !analytics && analyticsPending` flag, so the beams
  phase-sync. `:reveal="!!analytics"` — a data-less terminal (per-tile fetch
  error) snaps instead of playing the arrival pass; zero-run stub baselines
  are an answer and do reveal.
- The phase rules (cache hits mount straight to `loaded`, rising edges
  re-enter `loading`, background refresh never animates) live in the pure
  `utils/scanlinePhase.js`, unit-tested in `tests/unit/scanlinePhase.spec.js`.
  The store contract already guarantees the refresh half: `fleetGrid.hydrate`
  only sets `'loading'` when there is no cached payload.
- The grid overrides the primitive's token defaults with its own palette
  (`.t-charts .mini .scanline` → `--scan-core: var(--gv-blue)`,
  `--scan-track: var(--gv-bar-track)`), so both themes come from FleetGrid's
  existing `--gv-*` definitions.
- `prefers-reduced-motion`: static track, instant reveal (JS matchMedia skip
  + CSS belt). E2e guards in `e2e/dashboard-grid-view.spec.js` assert no
  element retains a `clip-path` after settle (the stuck-reveal bug class)
  and cover the reduced-motion path.

- **No-blink reveal**: during the arrival pass the dimmed track is wiped OUT
  behind the beam (the complementary `clip-path` of the content wipe), so
  each pixel shows either the track or the final content on its final
  background — the track's unmount at `loaded` is visually a no-op.

**Adoption is deliberately Dashboard-only for now** (product decision,
2026-08-08): Agent Detail keeps its existing loading states. Rolling the
primitive across further surfaces (Overview trend charts included) is
trinity-enterprise#253's charter.

### Executions info tile (trinity-enterprise#449)

The second adoption on this surface, and the first on the **info-tile chassis**
rather than an agent tile. Zone = `.ex-chart` (the 24-column chart), NOT the
whole tile body.

- **The instance is owned by the TILE, around its chart zone.** The headline
  (`.ex-head`) sits ABOVE it and the legend below, both outside the primitive.
  That is forced, not stylistic: the first frame of `scan-wipe` is
  `inset(0 100% 0 0)`, which clips every pixel of slot content — a headline
  inside the zone would blink at arrival — and the ACs require the em-dash
  headline to be VISIBLE while loading. Same shape `AgentTile`'s zones use.
- **`InfoTile` gains an `owns-loading` opt-in** (default off). The chassis
  renders the default slot only at `ready`, so without a handoff the tile's
  instance would first mount at `ready` with `loading = false` — an instant
  cache-hit mount that never reveals — while `.it-skel` still showed. With the
  opt-in the slot renders for `loading` AND `ready`, and both states compile to
  the same branch, so the instance is PATCHED across the edge, never remounted.
  A tile owns its loading face **only**: `error`/`empty` still replace the slot
  with the chassis message, so no terminal can be drawn under a loading track
  (learnings 2026-08-24).
- **Two pure rules**, in `utils/executionsTile.js` so a node-env suite can reach
  them: `scanlineProps(state)` → `{loading, reveal}` (only `'ready'` earns the
  reveal; `error`/`empty` snap) and `headlineFace(head, state)` → `—` for total
  and ok% while loading, `failed` held at 0 (rendering "— failed" would assert
  failures exist before anything was read — the ent#100 rule applied to the
  number rather than to the empty state).
- **`loading` is "no data yet", never "fetch in flight".** `tileState` is
  `'loading'` only before the first successful read, and `execTimelineLoaded`
  latches on that success and is never written false — so the 60s batch refresh
  swaps values in place with no beam. The latch is pinned at the layer that owns
  it in `tests/unit/fleetGridFailuresFetch.spec.js`, across a rejected refresh
  and a malformed 200.
- **One footprint, and `display: flow-root` on the zone.** The zone root and
  `.ex-chart` share one 70px literal (the root must be sized because the
  primitive's content wrapper is auto-height and empty while loading; the inner
  box must be sized because a percentage height does not resolve inside that
  wrapper). `flow-root` is load-bearing: `.scanline` is `position: relative` but
  not a BFC root, and `.scan-content`'s `margin: -4px` collapses through it and
  then with the head's 6px bottom margin. Measured in Chromium over this exact
  CSS — head→zone gap 6px→2px, chart 4px BELOW the track for the whole wipe,
  body 4px shorter; `flow-root` restores 6/0/0. Never `overflow: hidden` (it
  clips the primitive's deliberate bleed). The same latent offset exists in
  every consumer, so fixing the primitive's own root is a follow-up rather than
  a change made from inside one tile.
- **Theming**: `.ex-head ~ .ex-zone.scanline` → `--scan-core: var(--gv-blue)`,
  `--scan-track: var(--gv-bar-track)`. Three classes + the scoped attribute is
  (0,4,0), which beats the primitive's own `.dark .scanline` (0,3,0) regardless
  of stylesheet injection order; a two-class selector merely ties and wins by
  import order.
- **Accessibility, stated**: opting in drops the skeleton's `role="status"
  aria-label="Loading"` for this tile, so its loading face is the visible `—`
  plus the primitive's `aria-busy`. Same trade `AgentTile`'s zones already make;
  `announce` stays off because dozens of tiles must not each announce on a mass
  reveal. The chart's `role="img"` element is not rendered while loading, so its
  label can never claim "0 runs" during loading.
- **KNOWN GAP — retry gets no beam.** The store clears `execTimelineError` only
  on success, never before a retry fetch, so `'error' → 'ready'` skips
  `'loading'` and an explicit Retry snaps the chart in with no in-progress
  feedback. The honest fix is clearing the error on a **retry-initiated** fetch
  only — never on the background poll, which would blink the `24h · stale` stamp
  every 60s — and that is a store change outside ent#449. Recorded, not
  rationalised. (`'empty' → 'ready'` when executions start arriving on a later
  poll snaps for the same mechanical reason, and THAT one is correct under §6:
  late data on a poll is a background refresh, never a late celebration.)

**Why the other three info tiles keep the chassis skeleton in this pass**
(recorded decision, ent#449). `FleetSummaryTile` never enters `loading` at all
(`:state="agents.length ? 'ready' : 'empty'"`, and `Dashboard.vue` gates the
whole canvas behind the first roster read, so no tile mounts before it). The
other two — Recent failures and Subscription pressure — both render
`TileRowList`, whose four tracks are `repeat(var(--tr-rows), minmax(0,1fr))` at
`height: 100%`. Inside the primitive's deliberately auto-height `.scan-content`
that percentage does not resolve, and the row block stops matching the body.
Measured on the running Grid with a throwaway prototype (never committed),
against a control: bare `.tr` renders **135.5px into a 135.5px body** — an exact
fit, no overflow — while the same list wrapped in the primitive renders
**138.38px**, i.e. **+2.88px of silent overflow** clipped by
`.it-body { overflow: hidden }`, with the last row pushed past the clip edge,
identically in both themes and with or without an explicit height on the
wrapper. The control is the load-bearing half: it is what shows the overflow is
caused by the wrapping rather than pre-existing in the row list. Adopting there therefore means re-basing `TileRowList`'s row geometry
on definite heights FIRST: a layout change to two shipped tiles that ent#449 did
not scope. It is the follow-up's natural home — one change, both consumers,
per-row tracks under the beam — after which `owns-loading`, `.it-skel` and
`--gv-skel` can all be deleted and the chassis can render the slot for `loading`
unconditionally (or move to a chassis-OWNED instance with a `#head` slot above
it, which is the better end state and was rejected here only for scope).

4. **A slow or failed per-agent fetch degrades that one tile only.**

## Info tiles (widget chassis ent#325 · data tiles ent#100, ent#96)

A **second occupant type** shares the lattice with agent tiles under `widget:<id>`
keys in the same layout map, so drag / swap / tidy / keyboard / culling apply with
no second code path. The chassis itself — registry, key namespace, layout v2
migration, prefs-as-override-map — is documented under **#2126** and deliberately
not restated here; what follows is only what a data tile adds.

```
components/tiles/catalog.js            side-effect registration into GRID_WIDGETS
  └─ components/tiles/RecentFailuresTile.vue      (ent#100, default-on)
        ├─ components/InfoTile.vue                shell: scope/title/stamp/state/footer link
        ├─ components/tiles/parts/TileRowList.vue bounded [lead][primary][meta] + optional sub-line
        └─ utils/executionFailure.js              PURE: state machine, code marker, trigger label
```

**Props the chassis passes** (`FleetGrid.vue`): `:agents` = the **unfiltered**
roster (`orgAgents || agents`), and `:now` = the shared 1s tick, **only** when the
catalog entry declares `wantsTick: true`.

- Unfiltered because an info tile is *fleet*-scope: `props.agents` is the ent#261
  `visibleAgents` seam, narrowed live per keystroke by the `/` filter, so binding
  it would degrade every non-matching row's display label to a raw slug as the
  operator types — on a default-on tile. ent#305 built this seam for the same
  reason.
- `wantsTick` because binding the tick unconditionally forces a child update once
  per second, forever, for every tile on a canvas that also drags at 60fps; epic
  ent#94 queues eight tiles and most render no clock.
- `InfoTile` sets `inheritAttrs: false`, so a prop a tile does not declare cannot
  fall through onto `<article>` as a literal DOM attribute.

### Executions (ent#96) — the tile that needed a second dimension

```
components/tiles/ExecutionsTile.vue          (default-on, wantsTick: false)
  ├─ components/InfoTile.vue                 shell (`owns-loading`: the tile draws its own loading face)
  ├─ components/ScanlineReveal.vue           ent#449: ONE instance around the chart zone
  └─ utils/executionsTile.js                 PURE: stack order, columns, legend, headline, state,
                                             zone props + headline face
```

| Tile element | Source |
|---|---|
| 24 hourly columns, stacked by trigger | `GET /api/executions/timeline?group_by=hour&hours=24&split=trigger` |
| Stack + legend order | the SAME response's `trigger_order` (backend `_BUCKET_ORDER`) |
| Headline (runs · ok% · failed) | summed from the same buckets — never a second query |
| Live running / queued chips | `GET /api/executions/stats?hours=24` (those two fields are live, not windowed) |

**Why `split` rather than N calls.** The chart's axis is hours and its stack is
triggers; `/timeline` grouped one dimension at a time, so the tile would have
needed one request per bucket name — and then a column whose segments came from
ten responses could disagree with its own total. The endpoint folds the second
dimension server-side and **re-sums each bucket's totals from the split rows**,
so that disagreement is unrepresentable. Gap-filled hours carry `by_trigger: {}`,
never a missing key, so the renderer never has to tell "no runs" from "no field".

**Why failures are a rail, not a segment.** AC2 asks for failures to be visible
and never hidden inside totals. As a stack segment, "Failed" would have to be
subtracted from its trigger's segment to keep the column equal to runs — which
silently redefines every other segment as "runs that succeeded". The rail sits
below the stack on its own scale: the column still totals runs, failures are
visible, and the hover breakdown still names which trigger failed.

**Order comes from the server.** A bucket present in the data but missing from
`trigger_order` is appended rather than dropped — otherwise it would count toward
a column total while missing from its stack, which is the same "the chart does not
add up to itself" failure in the other direction.

### Recent failures (ent#100) — data sources (all existing)

| Tile element | Source |
|---|---|
| Failure rows (agent · trigger · age · message) | `GET /api/executions?status=failed&hours=24&limit=4` — **returns a BARE JSON ARRAY**, unlike every other fetcher in this store |
| "N in 24h" header stamp | `GET /api/executions/stats?hours=24` → `failed_count` |
| Agent display label | the `:agents` roster (lookup table, never a data source) |
| Row age | the shared 1s tick, corrected by the server clock offset read from the response's HTTP `Date` header (`utils/timestamps.js::serverSkewMs` — no backend change) |

Both GETs ride `stores/fleetGrid.js::refreshBatchData()`, the one 60s
visibility-aware poll, **gated on the tile being enabled**; a
`visibilitychange → visible` listener refreshes immediately on return-to-tab
rather than waiting out the interval (an event listener, not a second timer).
The tile itself never fetches — culling *unmounts* tiles, so an `onMounted`
fetch would re-issue on every pan.

Each GET owns its own `{data, loaded, error}` triple. Sharing one pair
manufactures a false green in whichever direction is left unguarded.

### The green empty state needs positive evidence

"No failures in 24h ✓" is a positive claim about the fleet on the fleet's own
monitoring surface. Three independent faults would otherwise produce it, and all
three are closed in `utils/executionFailure.js::failuresTileState` (a pure
function, because the unit suite is node-environment and cannot mount):

1. **a failed rows GET** — principle 15 / #1926: an empty state needs a fetch
   that succeeded and returned zero, never `list.length === 0`;
2. **a failed `/stats` GET** — the 24h total is a second request, so its failure
   means *unknown*, not zero; it is never inferred from `rows.length`, because a
   bounded page cannot yield a 24h total;
3. **an unenumerable fleet** — `accessible_agent_names` →
   `docker_service.list_all_agents_fast()`, which returns `[]` when the Docker
   client is None **and on any exception** (throttled warning). For a non-admin
   every fleet accessor then early-returns zeros at **HTTP 200**: the fetch
   "succeeds", `loaded` is honestly true, and a green all-clear is invented by an
   infrastructure fault. The same fault empties the Grid's own roster, so a
   non-empty roster is the enumerability signal available with no backend change.
   (The durable fix is ent#384's — resolve the accessible set from
   `db.get_all_agent_metadata()` — which is a backend change.)

A **fourth** route lives one layer up, in the store rather than the state
machine, and is closed there: `GET /api/executions` answers a bare array, so a
200 whose body is *not* an array is a fault — coercing it to `[]` while flipping
`loaded` true and `error` false would hand `failuresTileState` the byte-identical
shape of a healthy empty fleet, invisibly to the pure function's exhaustive
sweep. `fetchRecentFailures` treats it as a failed cycle instead, matching the
`/stats` fetcher, which already degrades an unreadable `failed_count` to `null`
(*unknown*, never zero). Pinned by `tests/unit/fleetGridFailuresFetch.spec.js`.

Note the asymmetry: a *refresh* failure over already-loaded rows stays `ready`
(stale-while-revalidate). Only the CONFIRMATION requires everything green on this
cycle.

`/stats` counts `status IN ('failed','error')` while the list endpoint filters
ONE status, so a fleet whose only recent failures are legacy `'error'` rows would
otherwise render "3 in 24h" beside a green ✓; that case renders an explanatory
line instead of the row list.

### Error-code taxonomy: read, never guessed (named AC deviation)

`schedule_executions` has no `error_code` column — the code lives on
`TerminalEnvelope` in memory and is discarded at the terminal write, leaving
`error_summary = SUBSTR(error, 1, 200)`. `failureCodeFromSummary` reads an
**anchored, lower-case, charset-bounded** `[code]` prefix when the platform
actually emitted one and returns `null` otherwise. It is deliberately not a
classifier: `services/failure_classifier.py` is a byte-identity-mirrored pair
with `src/scheduler/failure_classifier.py`, and a third copy in JavaScript
guessing from a truncation would be a new unenforced mirror producing labels
nobody can trust. The only writer of that marker today is
`pull_coordination_service.py`, dark until a pull pilot — so the chip is absent
on every current install and the freed width goes to the real message. Persisting
`error_code` is a follow-up; the chip then appears with no UI churn.

`error_summary` is agent/LLM-authored, prompt-injectable text: rendered as text
interpolation and bound attributes only, never `v-html`.

### Subscription pressure (ent#259) — the first admin-only tile

"How much is left on any of my subscriptions?" answered from the board. The
**inverse unit** of #471's per-agent pressure chip: that chip says whether *this
agent's* funding is strained and structurally cannot say *which subscription* is
the bottleneck, because agents share a subscription and burn one 5h window
between them — reading it off the board otherwise means grouping every agent
chip into buckets by eye.

```
components/tiles/SubscriptionPressureTile.vue     (adminOnly, default-on, wantsTick: false)
  ├─ components/InfoTile.vue                      shell
  ├─ components/tiles/parts/TileRowList.vue       one row per subscription
  ├─ utils/subscriptionPressureTile.js            ALL decisions (pure, node-env testable)
  └─ stores/subscriptions.js::fetchPressureData   roster + usage on the 60s batch poll
```

**Zero backend change**, per the operator ruling on ent#259 (2026-08-19): "a
small build on `GET /api/agents/subscription-pressure` + the extended
`GET /api/subscriptions/{id}/usage` once #471 merges". The roster comes from
`GET /api/subscriptions` and each row's figures from `/{id}/usage` — a fan-out
of one request per subscription, which at the real fleet size (one per Claude
account) is fewer requests than `fetchOpQueuePending` already makes on the same
poll. A batched endpoint was designed and **rejected**: it optimizes ~0.5 q/s,
and `assert_admin` rejects agent principals (#1890) so it would not even be
reusable by ent#351's agent-facing tools.

**First `adminOnly: true` tile, and not a style choice** — every endpoint it
reads is admin-gated (the payload carries per-subscription spend) and its footer
link goes to Settings, whose route is `requiresAdmin`. The flag also does the
gating for free: the widget key is absent for non-admins, so the batch fetch
never fires and there is no 403 loop. Because `isAdmin` is only confirmed once
`fetchUserProfile()` lands, the store also **watches the key appearing** and
re-polls — otherwise a cold load skips the fetch and the tile sits blank until
the next 60s tick. `fetchSubscriptionPressure()` (the per-agent chip feed) stays
**ungated**: chips and list badges must keep working while this tile is off.

**What the row may claim** — the honesty rules, all pinned in the pure module:

| Shown | Rule |
|---|---|
| `5h ▰▰▰ 97%   7d ▰▰ 88%` | **Both** rolling limits, each as a small 30×4px bar **plus** the number, coloured by its own band — green < 60, amber < 85, red ≥ 85 (`utilizationLevel`). The bar is a second glanceable channel, never the only one: colour also rides the number, the row carries a severity chip, and each window is `role="img"` with an `aria-label` spelling the reading out. Fill width is `fill` (clamped 0–100 by `barWidthPct`), NOT `pct` — an overage plan reports >100% and an unclamped `width: 137%` overruns its track and shoves the row out of a body that is `overflow: hidden`; the *number* stays unclamped so the overage is still reported. Track width is fixed so the two windows align into columns down the tile. Two windows rather than one because either can be the wall you hit: a subscription routinely sits at 20% of its 5h while its weekly is nearly gone, and one number cannot say which. Rendered ONLY when `source=anthropic` and the snapshot is ≤30 min old (`headroomIsFresh`); #471 established the number is real (`anthropic-ratelimit-unified-*` headers), so ent#259's "never a fake-precise X% left" is about FRAMING — utilization *consumed*, source-labelled — not about hiding a genuine reading. Labelled `5h`/`7d` with a visible `resets_at`. These were previously described here as **rolling** windows; ent#434 measured them and they are **fixed windows with a scheduled reset** — on a live instance `seven_day_resets_at` held constant at one midnight-UTC instant across five days of probes while utilization climbed 36→90, then stepped exactly +7 days. So the number is consumption accumulated *within* the current window, not a rolling average, and it drops to near-zero at the reset rather than decaying. The `5h`/`7d` labels stay in preference to "daily"/"weekly" because the reset is not calendar-aligned to the reader's timezone. An absent window is omitted rather than shown as `0%` |
| `near` chip | A window in the **red** band — **or the provider's own `allowed_warning` status, which can fire below that band and is better evidence precisely because it is theirs (#2396)** — raises severity to `warn` even with a spotless failure history — it is the only signal that exists *before* the first 429. Without it a subscription at 93% of its weekly ranks below one whose usage read merely failed, and gets pushed into the overflow. The chip distinguishes `429s` (already happened) from `near` (has not yet) |
| `3× 429` | the `rate_limit` **kind only**, never `failure_events_24h`, which also counts `auth` and pre-#471 `unknown` rows. Migration 0040 split them at the data layer; reporting the total under a "429" label would undo that fix in the UI |
| `rate-limited` | the backend's one-gate `rate_limited_now` only — a 24h count alone never claims "limited now". **Since #2352 that flag means real 429s**: its event half is scoped to `failure_kind = 'rate_limit'`, so an auth failure no longer renders here (it used to, via a kind-blind 2h predicate — a dead token read as quota exhaustion on every surface). **Nor does the provider's warning tier (#2396):** `allowed_warning` was read as a hard limit by the backend predicate, so a subscription that was merely *near* its weekly window wore a red `limit` chip while the provider was still serving it. It now scores `warn`/`near` |
| `token invalid` | `headroom.status == "invalid_token"` — the provider REFUSED the credential. It outranks `rate-limited` (#2353): a probe that could not authenticate learned nothing about the quota, so a limit claim there is unfounded, not merely less useful. It is also the only state on this list a person can act on immediately, and before #2353 it was reachable only by hovering. Read regardless of snapshot age — the deliberate inverse of the freshness gate above, because a *number* decays and "this credential was refused" does not |
| `auth` chip | a rejected token gets its OWN severity, ranked ABOVE `crit` in the row sort: the row needing a person sorts above the row needing a wait. The warn tier gains the same word for an auth-only 24h history (`warnReason: "auth"`, strict equality against the total so the per-agent chip — which sees only a total and an auth count — cannot disagree) — without it, an auth-only history would land in `warn` after the predicate split and render as `429s`, trading one wrong label for another |
| `no provider data` | `headroom.status == "error"` (transport failure, non-200, or a 200 carrying no unified headers). Ranked below the failure states — a failed probe says nothing — but ABOVE `ok`, which would assert health on no evidence |
| `nearing limit` | the provider's `allowed_warning` tier or the red band (#2396). A forecast, not a failure, so it ranks below everything that has actually gone wrong and above `ok`, which the row is not. **Scope, honestly:** the SFC binds `{{ row.meta }}` behind `v-else` on `v-if="row.windows"`, so on the tile this wording is reached only by a fresh warning-tier snapshot carrying a status but no utilization figure — the bars are the reading otherwise. It exists so `pressureHeadline` cannot say `ok` for a row this module scores `warn`; the operator-visible half of the fix is the lead chip going red `limit` → amber `near` |
| `≈$3.12 · 1.2k out` | output tokens and cost are real. **`input_tokens` is deliberately absent from the row face**: it is `SUM(schedule_executions.context_used)` — context-window *occupancy* per run, not tokens consumed — the same ruling architecture.md already made for the sibling ent#101 tile against `/executions/timeline`. It appears in the tooltip, labelled an estimate |
| `unavailable` | a failed per-subscription usage read renders as unavailable — never zeroes, never a healthy-looking row |

`showsReset` carries a third arm for the same reason (#2396): a provider-warned row at 78%
used to be (wrongly) `crit`, and `crit` is what put the reset on the row. Demoting it to
`warn` without that arm would have silently removed *when the limit clears* — the one
actionable fact — from the row whose entire message is "this is about to matter", and only
below the 85% band where the provider is the sole source of the warning.

Cost is always `≈`: a subscription is a flat fee, so the figure is
API-equivalent, not a bill. The tooltip states that 7d *contains* the 5h window
so the two are never read as additive, and surfaces
`headroom.status == "error"` as the reason the percentages are missing.
`invalid_token` was in this tooltip from the start — described as "the most
actionable state the payload carries and otherwise indistinguishable from 'no
provider data'" — and #2353 is that observation cashed out: it was ALSO
indistinguishable from real throttling, which is worse, so the state now leads
the row face and the tooltip keeps the remedy.

**Empty vs failed vs stale**, the three states this surface must not blur: the
empty branch requires a fetch that SUCCEEDED and returned zero (`listLoaded &&
!listError`), never `rows.length === 0`; a wrong-shaped 200 is a FAULT, not an
empty fleet (`stores/subscriptions.js` guards `Array.isArray`, mirroring the
ent#100 fetchers) — laundering it would tell an operator their subscriptions are
*not configured*, a different and much worse claim than "could not read them";
and a poll that fails *after* a good one keeps its rows and marks the stamp
`stale` rather than replacing real data with an error panel.

**Overflow is disclosed, not clipped.** Past the fixed track count a row is
clipped by `InfoTile`'s `overflow: hidden` with no scroll or ellipsis, so the
pure function returns `visibleRows`/`totalRows`, the last track becomes a
`+N more` link, and the stamp reads `3 of 9`. Sort is a **total** order
(severity → 429 volume → utilization → name) so equal rows cannot reshuffle
between polls, and the utilization term uses the **fullest** window — ranking on
the 5h alone buries a subscription whose weekly is the one about to run out.

Reading the dashboard drives #471's ambient headroom refresh — floored
server-side at one probe per 15 min per subscription. That is the intended
demand-driven design (an unwatched instance probes nothing); an open dashboard
keeping headroom warm is the point of the tile. The trend line is **ent#433's**
(headroom history): this tile ships point-in-time only, by explicit coordination.

### Chassis rules a list tile must honour

Centralised in `TileRowList.vue` rather than repeated per tile, because each is
dashboard-breaking when forgotten:

- **`.nodrag` on every interactive child** — `FleetGrid.onTilePointerDown` checks
  `e.target.closest('.nodrag')`; without it, clicking a row starts a tile drag.
- **No internal scroll, ever** — `FleetGrid.onWheel` calls `preventDefault()`
  unconditionally and zooms, so a nested `overflow-y` is unusable. Bounded data
  is bounded by construction (server `limit`) with the total stated.
- **Fixed row tracks + `nowrap` ellipsis** — `InfoTile`'s body is
  `overflow: hidden`, so an overrun neither scrolls nor ellipsizes: the last row
  silently vanishes, and the node-environment suite structurally cannot see it.
  Only the identity column may consume slack; meta columns and any chip are
  fixed-width with their own ellipsis, so the agent name is not what loses.
- **Route names must exist** — a `RouterLink` to an unknown route throws during
  render, aborts Vue's update for the whole tree and freezes the dashboard.

## Failure modes & edge cases

- Corrupt/unavailable localStorage → server record if any, else default; edits still reach the server (the cache is a convenience, not the record).
- Server unreachable (load or save) → cached/default layout, session-local edits, honest notice; retried on the next change / next mount.
- Stale tab (older `base_updated_at`) → 409: gesture retries once and wins, reconcile adopts the server record.
- Agent deleted/renamed mid-session → self-healing pass; a mid-drag removal
  cancels the drag cleanly.
- Stopped agent → Offline state, context chart flattens to a dash.
- Analytics fetch error with no cache → charts degrade to flat/na quietly.
- WS `workingState` entries leaked by missed end events are reconciled by
  the 15s context-stats poll (entries younger than one poll period are
  spared to avoid a stale response evicting a fresh start).

## Testing

`src/frontend/e2e/dashboard-grid-view.spec.js` — mode toggle + tile render
(@smoke), mode persistence across reload, drag-to-cell with socket preview +
layout persistence, tidy/reset, and Timeline coexistence (@smoke; Graph mode decommissioned #1689).

`src/frontend/e2e/grid-tile-loading-motion.spec.js` (ent#449) — the info-tile
half of the loading motion, in its own file because its mechanism (the
`owns-loading` handoff) and failure mode differ from the agent tiles' zones.
`'Executions info tile loads with the scanline, never the chassis skeleton'` is
DATA-CONTROLLED: a settle-only assertion cannot tell "the beam played and
finished" from "the primitive never mounted", since a quiet install has no
executions in 24h and the tile lands on the chassis `empty` message with the
slot never rendered. So the timeline read is held on a deferred while the
loading face is asserted (`.scan-track` present, `.it-skel` absent, headline at
`—`, no chart under the track), then fulfilled with a 24-bucket fixture and the
settled state asserted, including that no `.scan-content` retains a `clip-path`.
A reduced-motion twin asserts the same end state with no clip-path at any point.

Unit (node environment — pure modules and static source guards, no mounting):
`tests/unit/executionFailure.spec.js` (the ent#100 state machine, including an
exhaustive sweep proving no fault combination reaches the green ✓),
`tests/unit/timestamps.spec.js` (`formatCompactAge` boundaries + negative-age
floor, `serverSkewMs`), `tests/unit/gridTokens.spec.js` (now AUTO-DISCOVERING
every tile recursively, `parts/` included — it was a hand-written two-entry list,
so a new tile was unguarded until someone remembered it), and
`tests/unit/gridTileLinks.spec.js` (now brace-balanced over `link-to=`, `:to=`
and bare `to:` object literals across `components/tiles/**` — it previously
matched only a literal `link-to` ATTRIBUTE, so every per-row link was invisible
to the guard whose failure mode is a frozen dashboard).

ent#449 adds, in the same node-env style: `tests/unit/executionsTile.spec.js`
→ `describe('ent#449 chart zone — one loading motion')` — the two pure rules
driven through the real phase machine over the exact inputs the store emits
(first load reveals; a refresh, succeeding OR failing, never re-beams; both
data-less terminals snap; the retry gap is asserted as the gap it is), plus
source pins for the invariants the motion rests on: exactly ONE
`<ScanlineReveal>` with the branch INSIDE its slot, head → zone → legend order
(the first-frame clip AND the `~` selector's precondition in one assertion), no
surviving `head.*` read in the template, the shared 70px block, `display:
flow-root`, the `--gv-*` override on a (0,4,0) selector, and a term-by-term
chassis pin over `InfoTile.vue` (deliberately NOT a pin on `.it-skel` existing —
that would go red on the very follow-up meant to delete it).
`tests/unit/scanlinePhase.spec.js` gains one lifecycle: a remount after a
data-less terminal never plays a late reveal.
`tests/unit/fleetGridFailuresFetch.spec.js` gains the store-latch case above.

## Out of scope (tracked follow-ups)

Fleet KPI strip; "Needs your attention" + live-activity right rail;
`trinity-dashboard-view` / `trinity-dashboard-filter-owner` as further
`user_ui_preferences` keys; the widget-chassis documentation itself
(#2126 — the `widget:*` occupant type, what `InfoTile` deliberately lacks, the
org-overlay interlock, the layout v1→v2 copy-migration, prefs-as-override-map);
persisting `error_code` so the failure chip carries the platform taxonomy;
WS-driven early refresh for the failures tile; the sibling **Next schedules**
tile (ent#99), held; and the ent#449 follow-up chain — re-base `TileRowList` on
definite heights and adopt the scanline for Recent failures + Subscription
pressure, then delete `owns-loading` / `.it-skel` / `--gv-skel`, hoist the
`--scan-*` override to one grid-level rule (it currently exists twice, here and
in `AgentTile.vue`), give `ScanlineReveal`'s own root `display: flow-root`, and
close the retry-feedback gap in the store.

## Org overlay — department zones + reporting lines (trinity-enterprise#305)

Organizational layer over the same lattice; OSS-core. Full requirement:
`docs/memory/requirements/core-agent.md` § Grid Org Overlay.

**Data model (namespaced tags, no schema change).** Department =
`dept-<name>` tag; reporting line = `reports-to-<agent>` tag on the REPORT
agent (direction = which row carries the tag). Prefix constants live twice by
contract: `src/backend/db/tags.py` (`ORG_TAG_PREFIXES`) and
`src/frontend/src/utils/gridOrg.js` — keep in sync.

**Frontend flow.** `utils/gridOrg.js` (pure: parsing, `orgMeta` bootstrap
gate, `computeZones` hulls + `ZONE_CHROME` budget, `computeEdges` with
arrowheads, `arrangeByDept`, `tidyByDept`, `newcomerOrigin`, `deptSlot` hash
palette, `isOrgTag`) → `composables/useOrgOverlay.js` (all org state +
gestures: connect-port drag with live pill, drop-to-assign re-validated at
drop, zone-header block move with rAF throttling + drop-time re-validation,
canvas toast with Undo, New-department assign mode, zone-header remove mode)
→ `FleetGrid.vue`
(template layers: zones under wires under tiles; canvas-space panels) +
`AgentTile.vue` (dept ribbon via `--gv-dept-N` slot vars, light 600 / dark
400). Tag writes go through the **network store** (atomic `PUT /tags`
set-list; refetch-on-failure; `{previous, next}` returned for Undo).

**Assign and remove modes (#5325).** *New dept* arms `assignMode =
{dept, added}`: a plain click (no movement) or Enter on a focused tile calls
`assignModeClick`, which skips an agent already carrying `dept-<name>`, an
info tile, and an agent whose write is still in flight, so `added` — the
banner's "N so far" and the closing toast — counts different agents, not
clicks. A department zone's header carries **Remove agents**
(`data-testid="zone-remove"`, not on read-only bootstrap zones), which arms
`removeMode = {dept}` (the two modes and the New-dept popover exclude each
other; Done, Esc or the same button again ends it — it is a toggle with
`aria-pressed`, its hit area 24px tall at 100% zoom). A click or Enter on a
member calls `removeModeClick` → `networkStore.removeDept` (drops that one
`dept-*` tag, keeps the rest; same owner-gated `PUT /tags`). If the tile still
sits inside the zone's box (a member from the middle of the hull),
`gridOrg.cellOutOfZone` names the nearest free cell outside every zone box,
searched from just below the box in the tile's own column, and
`fleetGrid.moveTile` puts it there — only that tile moves; an edge member the
shrunk box no longer covers stays put, and an automatic (unsaved) board is
left to re-arrange itself. Toast with Undo restores the tags
(`setAgentTags(name, previous)`) and the old cell when it is still free; when
no member is left on the board the toast says its zone is gone and the mode
ends. While it is armed `removeMembers` marks members `.removable` (dashed
`--gv-red` outline on hover/focus, also its focus ring, 3:1 on the canvas) and
every other tile `.outside` (opacity .45) — the styling changes no geometry. A drag stays only a
move: the zone is a hull that follows its members, so a tile has no
"outside" to be dragged to. **Group by dept** calls
`arrangeByDept(agents, meta, layout)`, so the info tiles keep their cells and
the department blocks flow around them.

**Backend flow.** `routers/tags.py`: org namespaces are human-only
(`_guard_org_namespace` rejects agent principals — #1578 pattern; the
set-list guard checks the DELTA) and every mutation broadcasts
`agent_tags_changed` (network store patches by name — cross-browser
convergence without a roster poll). Rename: `metadata.py:rename_agent` calls
`db/tags.py:rename_reports_to_refs` in the SAME transaction
(delete-colliding-then-update; the `(agent_name, tag)` PK would otherwise
abort the whole rename). Hard purge: `agent_cleanup.py:cascade_delete` calls
`delete_reports_to_refs` (dangling refs must not re-attach to a reused name).
Soft delete keeps refs; `computeEdges` skips unplaced endpoints.

**Guardrails.** Zones derived (hull model) — never constrain the lattice;
bootstrap fallback (first plain tag = dept while zero `dept-*` exist
fleet-wide) renders READ-ONLY zones; `zoneAt` resolves overlap by smallest
hull; roster changes cancel all in-flight org gestures; spacing contract
(chrome 22/10/34/10 ≤ gaps 40/50) pinned by unit test.

**Testing.** `src/frontend/tests/unit/gridOrg.spec.js` +
`gridLayout.spec.js` (vitest, `npm run test:unit`, wired into
frontend-build.yml); `fleetGridDepartments5325.mount.spec.js` (the real
FleetGrid: assign count, remove mode with Undo, a removed tile leaving the
zone box and Undo putting it back, the button as a toggle, drag never removes,
Group by dept around info tiles); `tests/unit/test_305_org_tag_integrity.py` (rename
collision, purge sweep, namespace guard); e2e smoke in
`src/frontend/e2e/grid-org-overlay.spec.js`.
