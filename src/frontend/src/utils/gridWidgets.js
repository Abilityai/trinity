/**
 * Grid widget registry (trinity-enterprise#325, foundation for epic #94).
 *
 * Info tiles are just another occupant of the same magnetic lattice agent
 * tiles live on: same 384x216 chassis, same `--gv-*` tokens, same drag/swap/
 * tidy/keyboard physics. The ONLY thing that distinguishes them in the layout
 * map is the key namespace.
 *
 * ## Why a `widget:` key prefix rather than a second map
 *
 * The drag machinery in `FleetGrid.vue` is keyed entirely off `layout[name]`
 * and a `data-agent` attribute. Putting widgets in the SAME map means drag,
 * swap-with-preview, keyboard reorder, viewport culling and the snap socket
 * all work for widgets with no second code path — which is also the only way
 * "full parity with agent tiles" stays true as those behaviours evolve.
 *
 * `:` is safe as the separator because it cannot appear in an agent name:
 * `utils/helpers.sanitize_agent_name` strips everything outside
 * `[A-Za-z0-9_-]`, so a `widget:*` key can never collide with a real agent,
 * and `isWidgetKey` is an exact answer rather than a heuristic.
 *
 * ## Registry shape
 *
 * `{ id, title, icon, component, adminOnly, defaultOn, wantsTick, cells }`
 *
 * ## The prop contract the chassis honours (ent#100)
 *
 * `FleetGrid` renders `<component :is="entry.component" :agents :now />`:
 *
 *   - **`agents`** — the UNFILTERED fleet roster (`orgAgents || agents`, the
 *     seam #305 already established). It is a LOOKUP TABLE (display labels,
 *     "can the fleet be enumerated at all"), never a data source: a tile's
 *     numbers come from the store, which fetches on the one batch poll. It is
 *     deliberately not the ent#261 type-to-filter-narrowed list — an info tile
 *     is fleet-scope, so narrowing it would degrade every non-matching row's
 *     label to a raw slug, per keystroke, on a default-on tile.
 *   - **`now`** — the Grid's shared 1s tick, passed ONLY to tiles that declare
 *     `wantsTick: true`. Binding it unconditionally would force a child update
 *     once per second for every tile, forever, on a canvas that also drags at
 *     60fps; epic #94 queues eight tiles, most of which render no clock.
 *
 * A tile needing anything else reads a store — it must NOT fetch in
 * `onMounted`, because viewport culling unmounts it and panning would re-issue.
 *
 * `cells` is declared now and deliberately ignored by v1 rendering: every
 * tile occupies one cell. Multi-cell occupancy is epic #94's stated v2, and
 * declaring the field now means the catalog entries do not have to be rewritten
 * when `gridLayout.js` learns occupancy — the registry is the thing a future
 * "add custom tile" feature appends to, so its shape wants to be stable.
 */

import { COORD_LIMIT, centredStart } from './gridLayout'

export const WIDGET_PREFIX = 'widget:'

/** True for a layout key that belongs to an info tile rather than an agent. */
export function isWidgetKey(key) {
  return typeof key === 'string' && key.startsWith(WIDGET_PREFIX)
}

/** `widget:fleet-summary` -> `fleet-summary`. */
export function widgetIdFromKey(key) {
  return isWidgetKey(key) ? key.slice(WIDGET_PREFIX.length) : null
}

/** `fleet-summary` -> `widget:fleet-summary`. */
export function widgetKey(id) {
  return `${WIDGET_PREFIX}${id}`
}

/**
 * The tile catalog.
 *
 * v1 ships ONE tile — the chassis needs a real occupant for "default-on tiles
 * render above the constellation" to be a testable claim rather than an
 * assertion about an empty list, and epic #94's own acceptance criteria
 * require it. It is deliberately the cheapest possible tile: it reads the
 * agent array the grid already holds and issues no request, so the chassis
 * carries no data dependency of its own and cannot be blocked by the sibling
 * `GET /api/executions/timeline` work.
 *
 * The real catalog (#95 host resources, #96 executions, #97 Cornelius mind,
 * #98 cost, #99 next schedules, #100 recent failures, #101 tokens, #259
 * subscription pressure) appends here, one entry per sub-issue.
 *
 * `component` is a resolved component, not a name string: an unknown name
 * fails at render as a blank tile, whereas an unresolved import fails at build.
 */
export const GRID_WIDGETS = []

/** Register a tile. Exported so sub-issues add catalog entries in one line. */
export function registerWidget(entry) {
  const existing = GRID_WIDGETS.findIndex((w) => w.id === entry.id)
  const normalized = {
    adminOnly: false,
    defaultOn: false,
    wantsTick: false,
    cells: { w: 1, h: 1 },
    ...entry,
  }
  if (existing >= 0) GRID_WIDGETS[existing] = normalized
  else GRID_WIDGETS.push(normalized)
  return normalized
}

/** Catalog entry by id, or null. */
export function widgetById(id) {
  return GRID_WIDGETS.find((w) => w.id === id) || null
}

/**
 * The tiles this viewer may see: catalog minus `adminOnly` for non-admins.
 *
 * Visibility is a SEPARATE question from access. This only decides what is
 * offered in the "Tiles" menu and rendered; every tile's data still comes
 * from an access-scoped endpoint, so hiding is a UI courtesy and never the
 * control (epic #94 AC: "all tile data inherits endpoint access scoping").
 */
export function catalogFor(isAdmin) {
  return GRID_WIDGETS.filter((w) => !w.adminOnly || isAdmin)
}

/**
 * Is this tile on, given the user's stored preferences?
 *
 * `prefs` is a sparse `{ id: boolean }` OVERRIDE map, not a list of enabled
 * ids. Absent means "follow the catalog's `defaultOn`", which is what makes a
 * tile added in a later release appear for existing users instead of staying
 * invisible behind a stale allow-list — and equally lets a user keep a
 * default-on tile switched off. "Reset" is therefore just `prefs = {}`.
 */
export function isWidgetEnabled(entry, prefs = {}) {
  if (!entry) return false
  const override = prefs[entry.id]
  return typeof override === 'boolean' ? override : !!entry.defaultOn
}

/** Keys of the tiles that should currently be on the board, in catalog order. */
export function enabledWidgetKeys(isAdmin, prefs = {}) {
  return catalogFor(isAdmin)
    .filter((w) => isWidgetEnabled(w, prefs))
    .map((w) => widgetKey(w.id))
}

/**
 * Default placement for info tiles: the row directly ABOVE the agent block,
 * centred over the block's columns, filled left-to-right in catalog order;
 * what does not fit spills into the row above that.
 *
 * Above rather than into the agent area is what makes epic #94's "default-on
 * tiles appear without moving any saved agent position" true by construction:
 * every seeded row is above the topmost agent, so no agent cell is ever
 * claimed. Directly above and centred, rather than a fixed band starting three
 * rows up at column 0, is what keeps the board one compact block: the old band
 * left two empty rows between the tiles and the fleet and pinned the tiles to
 * the left edge of a fleet narrower or wider than them, and fit-view then
 * centred a box that was mostly empty.
 *
 * `isBlocked(c, r)` lets the caller veto a cell. The org overlay (#305) is the
 * reason it exists: a department whose members were dragged upward has a zone
 * hull that reaches above the fleet, and a widget seeded inside that frame
 * would read as a member of a department it has nothing to do with. Optional.
 */
export function seedWidgetCells(layout, keys, isBlocked = null) {
  const out = {}
  if (!keys || keys.length === 0) return out
  const occupied = new Set()
  let minC = Infinity
  let maxC = -Infinity
  let minR = Infinity
  for (const [k, p] of Object.entries(layout || {})) {
    if (!p || !Number.isInteger(p.c) || !Number.isInteger(p.r)) continue
    occupied.add(`${p.c},${p.r}`)
    if (isWidgetKey(k)) continue
    minC = Math.min(minC, p.c)
    maxC = Math.max(maxC, p.c)
    minR = Math.min(minR, p.r)
  }
  const hasFleet = minR !== Infinity
  const centre = hasFleet ? (minC + maxC) / 2 : 0
  // How far either side of the centred run a row may look for a free cell
  // before giving up on it and moving a row up: wide enough to step around a
  // vetoed frame, narrow enough that a tile never lands far off to one side.
  const reach = keys.length + (hasFleet ? maxC - minC + 1 : 0) + 2
  const free = (c, r) =>
    Math.abs(c) <= COORD_LIMIT &&
    !occupied.has(`${c},${r}`) &&
    !(isBlocked && isBlocked(c, r))

  let pending = [...keys]
  for (let r = hasFleet ? minR - 1 : -1; pending.length && r >= -COORD_LIMIT; r--) {
    // Free cells of this row, nearest the centre first (ties left), then the
    // chosen ones read left-to-right so catalog order survives.
    const start = centredStart(centre, pending.length)
    const mid = start + (pending.length - 1) / 2
    const cells = []
    for (let c = Math.floor(mid - reach); c <= Math.ceil(mid + reach); c++) {
      if (free(c, r)) cells.push(c)
    }
    cells.sort((a, b) => Math.abs(a - mid) - Math.abs(b - mid) || a - b)
    const chosen = cells.slice(0, pending.length).sort((a, b) => a - b)
    chosen.forEach((c, i) => {
      out[pending[i]] = { c, r }
      occupied.add(`${c},${r}`)
    })
    pending = pending.slice(chosen.length)
  }
  // Unreachable in practice (a full lattice above the fleet); never drop a tile.
  for (const key of pending) {
    let c = 0
    while (occupied.has(`${c},${-COORD_LIMIT}`) && c < COORD_LIMIT) c++
    out[key] = { c, r: -COORD_LIMIT }
    occupied.add(`${c},${-COORD_LIMIT}`)
  }
  return out
}

// --- catalog registration lives ELSEWHERE, on purpose --------------------
//
// This module stays PURE (no `.vue` imports) so `vitest.config.js`'s node
// environment can import it directly — the registry, the key namespace and
// the seeding band are exactly the logic that needs unit tests, and they
// would be untestable here if importing this file dragged in an SFC.
// `gridOrg.js` also imports `isWidgetKey` from here, so a component import
// would break the existing `gridOrg.spec.js` too.
//
// Catalog entries therefore live in `components/tiles/catalog.js`, which
// `FleetGrid.vue` imports for its side effect. Sub-issues add their tile
// there, in one `registerWidget({...})` block.
