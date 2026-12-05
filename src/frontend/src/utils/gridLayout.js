/**
 * Pure lattice-layout helpers for the Dashboard Grid view (trinity-enterprise#47).
 *
 * The Grid view places agent tiles on a sparse, unbounded integer lattice
 * (negative coordinates included). Layout = map `agentName → {c, r}`.
 * These functions own all coordinate math so the store and components stay
 * free of layout edge cases. No DOM, no Vue — plain data in, data out.
 */

// Interaction constants from the approved design of record (issue #47 mockup).
// GAP_X exceeds the 26px avatar overhang, so a protruding avatar always
// floats in clear space between columns.
// Org-overlay revision: gaps are sized so a department-zone frame's chrome
// (22px left / 10px right / 34px header top / 10px bottom, see gridOrg.js)
// fits INSIDE the regular gap — two different zones can occupy adjacent
// rows/columns with no spacer cells and no frame collision.
export const CELL_W = 384
export const CELL_H = 216
export const GAP_X = 40
export const GAP_Y = 50
export const COORD_LIMIT = 60 // sanity bound, ~unbounded in practice
export const Z_MIN = 0.25
export const Z_MAX = 1.6

export function cellXY(c, r) {
  return [c * (CELL_W + GAP_X), r * (CELL_H + GAP_Y)]
}

export function cellFromCenter(cx, cy) {
  const c = Math.round(cx / (CELL_W + GAP_X))
  const r = Math.round(cy / (CELL_H + GAP_Y))
  return {
    c: Math.max(-COORD_LIMIT, Math.min(COORD_LIMIT, c)),
    r: Math.max(-COORD_LIMIT, Math.min(COORD_LIMIT, r)),
  }
}

function key(c, r) {
  return `${c},${r}`
}

function occupiedSet(layout, exceptName = null) {
  const occ = new Set()
  for (const [name, p] of Object.entries(layout)) {
    if (name === exceptName) continue
    occ.add(key(p.c, p.r))
  }
  return occ
}

function isValidPos(p) {
  return (
    p &&
    Number.isInteger(p.c) &&
    Number.isInteger(p.r) &&
    Math.abs(p.c) <= COORD_LIMIT &&
    Math.abs(p.r) <= COORD_LIMIT
  )
}

/**
 * Walk lattice cells in growing rings around `(oc, or_)` and return the first
 * free one. Ring order scans top-to-bottom, left-to-right within each ring so
 * placement reads naturally. Always terminates: the lattice is bounded by
 * COORD_LIMIT and callers never hold more tiles than cells.
 */
export function nearestFreeCell(layout, oc = 0, or_ = 0, exceptName = null) {
  const occ = occupiedSet(layout, exceptName)
  if (!occ.has(key(oc, or_))) return { c: oc, r: or_ }
  for (let radius = 1; radius <= COORD_LIMIT * 2; radius++) {
    for (let dr = -radius; dr <= radius; dr++) {
      for (let dc = -radius; dc <= radius; dc++) {
        if (Math.max(Math.abs(dc), Math.abs(dr)) !== radius) continue
        const c = oc + dc
        const r = or_ + dr
        if (Math.abs(c) > COORD_LIMIT || Math.abs(r) > COORD_LIMIT) continue
        if (!occ.has(key(c, r))) return { c, r }
      }
    }
  }
  return { c: oc, r: or_ } // unreachable in practice
}

/**
 * Default layout for a fleet: reading-order grid near the origin, system
 * agent first. Deterministic for a given agent list.
 */
export function defaultLayout(agentNames, systemNames = new Set()) {
  const sorted = [...agentNames].sort((a, b) => {
    const sa = systemNames.has(a) ? 0 : 1
    const sb = systemNames.has(b) ? 0 : 1
    return sa - sb || a.localeCompare(b)
  })
  const cols = Math.max(3, Math.ceil(Math.sqrt(sorted.length)))
  const layout = {}
  sorted.forEach((name, i) => {
    layout[name] = { c: i % cols, r: Math.floor(i / cols) }
  })
  return layout
}

/**
 * Self-healing pass (#47 AC): reconcile a saved layout against the live
 * agent list.
 *   - new agents take the first free cell near the origin — or, when the
 *     caller provides `originFor(name)`, near that agent-specific origin
 *     (the org overlay uses this to place a newcomer beside its department's
 *     zone hull instead of at the board origin)
 *   - deleted agents leave their gap (their entries are dropped)
 *   - an invalid or colliding saved position resolves to the nearest free cell
 * Returns `{ layout, changed }` — `changed` signals the caller to re-persist.
 */
export function normalizeLayout(saved, agentNames, originFor = null, widgetKeys = []) {
  const layout = {}
  let changed = false
  // Agents FIRST, then widgets (ent#325). Order matters: on a collision the
  // first pass keeps whoever it reaches first, and an agent's saved position
  // is the one a user is more likely to have arranged deliberately — an info
  // tile evicted to a neighbouring cell is a smaller surprise than a fleet
  // constellation shifting under them.
  const names = [...agentNames, ...widgetKeys]
  const source = saved && typeof saved === 'object' ? saved : {}
  const live = new Set(names)

  // Drop entries for occupants that no longer exist (gap remains free).
  // `live` covers widgets too — checking against `agentNames` alone would
  // report `changed` on every pass for any board carrying a widget, which
  // re-persists localStorage once per reconcile forever.
  if (Object.keys(source).some((n) => !live.has(n))) changed = true

  // First pass: keep valid, non-colliding saved positions.
  const pending = []
  for (const name of names) {
    const p = source[name]
    if (isValidPos(p) && !occupiedSet(layout).has(key(p.c, p.r))) {
      layout[name] = { c: p.c, r: p.r }
    } else {
      pending.push(name)
      if (p !== undefined) changed = true
    }
  }

  // Second pass: place newcomers / evicted entries near their origin.
  // `originFor` is agent-only by contract (a widget has no department, so the
  // org overlay has no zone to seed it beside) — widgets fall through to the
  // board origin here, and their DEFAULT placement is owned by
  // `gridWidgets.seedWidgetCells`, which knows about the band above the fleet.
  for (const name of pending) {
    const origin =
      (originFor && !name.startsWith('widget:') && originFor(name, layout)) ||
      { c: 0, r: 0 }
    const o = isValidPos(origin) ? origin : { c: 0, r: 0 }
    layout[name] = nearestFreeCell(layout, o.c, o.r)
    changed = true
  }
  return { layout, changed }
}

/**
 * Tidy up (#47): compact row-by-row preserving reading order, anchored at
 * the layout's own top-left. Column count fixed at 3 per the design of
 * record. Returns a new layout map.
 */
export function tidyLayout(layout) {
  const names = Object.keys(layout)
  if (names.length === 0) return {}
  let minC = Infinity
  let minR = Infinity
  for (const p of Object.values(layout)) {
    if (p.c < minC) minC = p.c
    if (p.r < minR) minR = p.r
  }
  // Clamp the anchor so the compacted block stays inside COORD_LIMIT —
  // otherwise the next normalize pass would evict the out-of-bounds tiles.
  const rows = Math.ceil(names.length / 3)
  minC = Math.max(-COORD_LIMIT, Math.min(minC, COORD_LIMIT - 2))
  minR = Math.max(-COORD_LIMIT, Math.min(minR, COORD_LIMIT - rows + 1))
  const sorted = names.sort(
    (x, y) => layout[x].r - layout[y].r || layout[x].c - layout[y].c
  )
  const out = {}
  sorted.forEach((name, i) => {
    out[name] = { c: minC + (i % 3), r: minR + Math.floor(i / 3) }
  })
  return out
}

/**
 * World-space bounding box of the current constellation (used by fit-view).
 */
export function layoutBBox(layout) {
  const positions = Object.values(layout)
  if (positions.length === 0) {
    return { x: 0, y: 0, w: CELL_W, h: CELL_H }
  }
  let minC = Infinity
  let maxC = -Infinity
  let minR = Infinity
  let maxR = -Infinity
  for (const p of positions) {
    if (p.c < minC) minC = p.c
    if (p.c > maxC) maxC = p.c
    if (p.r < minR) minR = p.r
    if (p.r > maxR) maxR = p.r
  }
  return {
    x: minC * (CELL_W + GAP_X),
    y: minR * (CELL_H + GAP_Y),
    w: (maxC - minC) * (CELL_W + GAP_X) + CELL_W,
    h: (maxR - minR) * (CELL_H + GAP_Y) + CELL_H,
  }
}

/**
 * World-space box of everything fit-view must show: the tiles, the half-out
 * avatar overhang on the left edge (AVATAR_OVERHANG), and any extra rects the
 * caller draws around them — the org overlay's department frames, whose
 * header band rises above the top row. Without the frames a fit could clip a
 * zone header; without the overhang it clips the leftmost avatar.
 */
export const AVATAR_OVERHANG = 28

export function contentBBox(layout, rects = []) {
  const b = layoutBBox(layout)
  let x0 = b.x - AVATAR_OVERHANG
  let y0 = b.y
  let x1 = b.x + b.w
  let y1 = b.y + b.h
  for (const z of rects || []) {
    if (!z || !(z.w > 0) || !(z.h > 0)) continue
    x0 = Math.min(x0, z.x)
    y0 = Math.min(y0, z.y)
    x1 = Math.max(x1, z.x + z.w)
    y1 = Math.max(y1, z.y + z.h)
  }
  return { x: x0, y: y0, w: x1 - x0, h: y1 - y0 }
}

/**
 * The view transform that centres `box` in a `vw` × `vh` viewport on BOTH
 * axes, at the largest zoom that fits it inside `pad` px of margin (capped at
 * `zMax`, so a two-tile fleet is not blown up past reading size, and floored
 * at `zMin`). Returns null for an unmeasured viewport — the caller fits again
 * once it has a size, rather than centring on 0 × 0.
 */
export function fitTransform(box, vw, vh, { pad = 56, zMin = 0.15, zMax = 1.1 } = {}) {
  if (!vw || !vh || !box || !(box.w > 0) || !(box.h > 0)) return null
  const z = Math.max(zMin, Math.min((vw - pad) / box.w, (vh - pad) / box.h, zMax))
  return {
    z,
    tx: (vw - box.w * z) / 2 - box.x * z,
    ty: (vh - box.h * z) / 2 - box.y * z,
  }
}

/**
 * First column of a run of `n` cells centred on column `centre` (a half
 * column allowed). An exact tie goes left, the org chart's rule for an even
 * span, so every centring on the lattice rounds the same way.
 */
export function centredStart(centre, n) {
  const s = Math.ceil(centre - (n - 1) / 2 - 0.5)
  return s === 0 ? 0 : s // never -0
}

/** Name of the agent occupying `(c, r)`, or null. */
export function occupantAt(layout, c, r, exceptName = null) {
  for (const [name, p] of Object.entries(layout)) {
    if (name === exceptName) continue
    if (p.c === c && p.r === r) return name
  }
  return null
}
