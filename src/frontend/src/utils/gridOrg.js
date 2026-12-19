/**
 * Org-overlay helpers for the Dashboard Grid view (zones + reporting lines,
 * trinity-enterprise#305). Pure functions over the existing lattice layout;
 * no DOM, no Vue. The grid's coordinate model is untouched — zones are
 * DERIVED (hull model) from wherever the member tiles sit, never a
 * constraint.
 *
 * Data conventions (reads tolerant, writes namespaced):
 *   department      → `dept-<name>` tag on the agent
 *   reporting line  → `reports-to-<agent>` tag on the REPORT agent
 *                     (direction is encoded by which row carries the tag)
 *   bootstrap mode  → while NO agent in the fleet carries a `dept-*` tag,
 *                     an agent's first plain tag counts as its department so
 *                     existing tag-organized fleets see zones on day one.
 *                     Bootstrap zones are READ-ONLY (never drop-assigned) and
 *                     the fallback switches off fleet-wide the moment the
 *                     first explicit `dept-*` tag appears.
 * (Hyphen namespaces, not colons — the tags API allows [a-z0-9-] only.
 *  Server-side these prefixes are reserved against agent-principal writes;
 *  keep in sync with ORG_TAG_PREFIXES in src/backend/db/tags.py.)
 */

import { CELL_W, CELL_H, GAP_X, GAP_Y, COORD_LIMIT, cellXY, centredStart, nearestFreeCell } from './gridLayout'
import { isWidgetKey } from './gridWidgets'

/**
 * Layout entries that are NOT agents — today, info tiles (ent#325).
 *
 * Both arrange helpers below rebuild a FRESH map keyed from the `agents`
 * array, and `fleetGrid.applyLayout` replaces the layout wholesale, so
 * without this every `widget:*` position was destroyed by a single "Tidy up"
 * or "Group by dept" the moment the org overlay was on. Seeding the output
 * with these keys first both preserves them and makes them obstacles the
 * agent placement flows around, since both helpers place through
 * `nearestFreeCell`.
 */
function nonAgentEntries(layout, agents) {
  const agentNames = new Set((agents || []).map((a) => a.name))
  const out = {}
  for (const [k, p] of Object.entries(layout || {})) {
    if (!agentNames.has(k) && isWidgetKey(k)) out[k] = { c: p.c, r: p.r }
  }
  return out
}

/**
 * Where an arranged block of agent cells goes, given the info tiles that keep
 * their cells. `cells` are `[name, c, r]` relative to the block's own origin
 * (top-left at 0,0); `fixed` is the info-tile map. Returns the `{c, r}` to add
 * to every cell.
 *
 * With no info tiles the block stays at the origin, so a fleet without tiles
 * lays out exactly as it always has. With tiles, the block goes DIRECTLY
 * under them and centred on them (ties left): the board reads as one
 * composition (tiles over fleet) that fit-view can centre in the viewport,
 * rather than tiles pinned to the left edge three rows up and a narrow fleet
 * under their first column. If a tile sits where the block would go (a
 * hand-moved tile) the nearest free offset is used: rows downward, columns
 * nearest the centre first. The block always lands inside the cells the
 * loader accepts (|c|, |r| <= COORD_LIMIT), so a reload never moves it.
 */
export function blockOrigin(cells, fixed) {
  const tiles = Object.values(fixed || {})
  if (!tiles.length || !cells.length) return { c: 0, r: 0 }
  const taken = new Set(tiles.map((p) => `${p.c},${p.r}`))
  let w = 0
  let h = 0
  for (const [, c, r] of cells) {
    w = Math.max(w, c + 1)
    h = Math.max(h, r + 1)
  }
  const tMinC = Math.min(...tiles.map((p) => p.c))
  const tMaxC = Math.max(...tiles.map((p) => p.c))
  const tMaxR = Math.max(...tiles.map((p) => p.r))
  const prefC = centredStart((tMinC + tMaxC) / 2, w)
  const fits = (oc, or_) =>
    oc >= -COORD_LIMIT &&
    or_ >= -COORD_LIMIT &&
    oc + w - 1 <= COORD_LIMIT &&
    or_ + h - 1 <= COORD_LIMIT &&
    cells.every(([, c, r]) => !taken.has(`${c + oc},${r + or_}`))
  // Column offsets nearest the preferred one first (ties left), clamped to
  // the lattice so a wide block slides inward instead of being refused.
  const lo = -COORD_LIMIT
  const hi = COORD_LIMIT - w + 1
  const cols = []
  for (let oc = lo; oc <= hi; oc++) cols.push(oc)
  cols.sort((a, b) => Math.abs(a - prefC) - Math.abs(b - prefC) || a - b)
  for (let or_ = tMaxR + 1; or_ + h - 1 <= COORD_LIMIT; or_++) {
    for (const oc of cols) if (fits(oc, or_)) return { c: oc, r: or_ }
  }
  // No room under the tiles (they sit near the bottom of the lattice): scan
  // the whole lattice top-down. Columns are never more than COORD_LIMIT + 1
  // wide, so some offset exists unless the tiles fill every candidate row.
  for (let or_ = -COORD_LIMIT; or_ + h - 1 <= COORD_LIMIT; or_++) {
    for (const oc of cols) if (fits(oc, or_)) return { c: oc, r: or_ }
  }
  return { c: 0, r: 0 }
}

export const DEPT_PREFIX = 'dept-'
export const REPORTS_PREFIX = 'reports-to-'

/** Mirror of the tags router's cap (routers/tags.py) — client preflight only. */
export const TAG_MAX_LENGTH = 50

/**
 * Zone-frame chrome budget in px. The lattice gaps in gridLayout.js are sized
 * so this chrome fits INSIDE a regular gap — two departments can occupy
 * adjacent rows/columns with no spacer cells and no frame collision. The
 * contract (left+right ≤ GAP_X, top+bottom ≤ GAP_Y) is pinned by a unit test.
 */
export const ZONE_CHROME = { left: 22, right: 10, top: 34, bottom: 10 }

/** True for tags that carry org-overlay facts — generic tag UIs hide these. */
export function isOrgTag(tag) {
  return (
    typeof tag === 'string' &&
    (tag.startsWith(DEPT_PREFIX) || tag.startsWith(REPORTS_PREFIX))
  )
}

/** Client preflight for the router's 50-char tag cap. */
export function orgTagFits(prefix, value) {
  return (prefix + value).length <= TAG_MAX_LENGTH
}

/**
 * Fleet-wide org context. `bootstrap` = no explicit `dept-*` tag anywhere,
 * which is the only state where the plain-tag fallback applies.
 */
export function orgMeta(agents) {
  const bootstrap = !agents.some((a) =>
    (a.tags || []).some((t) => t.startsWith(DEPT_PREFIX) && t.length > DEPT_PREFIX.length)
  )
  return { bootstrap }
}

/** Department of an agent under the given org context, or null. */
export function deptOf(agent, meta) {
  const tags = agent.tags || []
  const namespaced = tags.find(
    (t) => t.startsWith(DEPT_PREFIX) && t.length > DEPT_PREFIX.length
  )
  if (namespaced) return namespaced.slice(DEPT_PREFIX.length)
  const m = meta || { bootstrap: true }
  if (!m.bootstrap) return null
  return tags.find((t) => !isOrgTag(t)) || null
}

/** Manager names this agent reports to (usually 0 or 1, multiple allowed). */
export function managersOf(agent) {
  return (agent.tags || [])
    .filter((t) => t.startsWith(REPORTS_PREFIX) && t.length > REPORTS_PREFIX.length)
    .map((t) => t.slice(REPORTS_PREFIX.length))
}

/** All departments present in a fleet under the given context, sorted. */
export function allDepts(agents, meta) {
  const m = meta || orgMeta(agents)
  return [...new Set(agents.map((a) => deptOf(a, m)).filter(Boolean))].sort()
}

/**
 * Stable palette slot for a department: hash of the NAME, not its position
 * in the current dept list — adding or removing a department never recolors
 * the others. 8 slots (`--gv-dept-0..7` CSS vars themed in FleetGrid.vue);
 * distinct departments may share a slot past 8 — accepted, and zone labels /
 * ribbons always carry the name so identity never rides on hue alone.
 */
export const DEPT_SLOT_COUNT = 8

export function deptSlot(dept) {
  let h = 5381
  for (let i = 0; i < dept.length; i++) {
    h = ((h << 5) + h + dept.charCodeAt(i)) >>> 0
  }
  return h % DEPT_SLOT_COUNT
}

/** name → { name: dept, slot } for ribbon rendering on tiles. */
export function deptInfoByAgent(agents, meta) {
  const m = meta || orgMeta(agents)
  const map = {}
  for (const a of agents) {
    const d = deptOf(a, m)
    if (d) map[a.name] = { name: d, slot: deptSlot(d) }
  }
  return map
}

/**
 * Derived zone hulls: one pixel rect per department, wrapping the bounding
 * box of its placed member tiles, padded by ZONE_CHROME (left pad clears the
 * half-out avatar; top pad is the header band). `readOnly` marks bootstrap
 * (fallback-derived) zones — they render but never accept drop-assign.
 */
export function computeZones(layout, agents, meta) {
  const m = meta || orgMeta(agents)
  const groups = new Map()
  for (const a of agents) {
    const d = deptOf(a, m)
    if (!d || !layout[a.name]) continue
    if (!groups.has(d)) groups.set(d, { members: [], running: 0 })
    const g = groups.get(d)
    g.members.push(a.name)
    if ((a.status || '').toLowerCase() === 'running') g.running++
  }
  const zones = []
  for (const [dept, g] of groups.entries()) {
    let minC = Infinity
    let maxC = -Infinity
    let minR = Infinity
    let maxR = -Infinity
    for (const n of g.members) {
      const p = layout[n]
      if (p.c < minC) minC = p.c
      if (p.c > maxC) maxC = p.c
      if (p.r < minR) minR = p.r
      if (p.r > maxR) maxR = p.r
    }
    const [x0, y0] = cellXY(minC, minR)
    const [x1, y1] = cellXY(maxC, maxR)
    zones.push({
      dept,
      slot: deptSlot(dept),
      x: x0 - ZONE_CHROME.left,
      y: y0 - ZONE_CHROME.top,
      w: x1 + CELL_W - x0 + ZONE_CHROME.left + ZONE_CHROME.right,
      h: y1 + CELL_H - y0 + ZONE_CHROME.top + ZONE_CHROME.bottom,
      count: g.members.length,
      running: g.running,
      readOnly: m.bootstrap,
      anchor: { c: minC, r: minR },
      extent: { maxC, maxR },
    })
  }
  return zones.sort((a, b) => a.dept.localeCompare(b.dept))
}

/**
 * Point-in-zone test for the drag-to-assign drop affordance. Overlapping
 * hulls (interleaved manual layouts) resolve to the SMALLEST hit — the most
 * specific zone under the cursor, and deterministic.
 */
export function zoneAt(zones, x, y) {
  let best = null
  for (const z of zones) {
    if (x < z.x || x > z.x + z.w || y < z.y || y > z.y + z.h) continue
    if (!best || z.w * z.h < best.w * best.h) best = z
  }
  return best
}

/**
 * Reporting-line routing (#2066). Lines are an org chart: they leave a
 * manager at BOTTOM-centre and enter a report at TOP-centre, always, and run
 * only through the lattice gaps:
 *
 *   - BUS_DROP: the horizontal "bus" sits this far below the manager row. It
 *     is the corridor between a zone frame's bottom chrome and the next row's
 *     zone header (ZONE_CHROME contract), so a bus never crosses a zone label.
 *     Every report of one manager shares that bus, so siblings read as one
 *     tree, not a fan of separate curves.
 *   - LANE_X: vertical detours run this far right of a column's right edge:
 *     the corridor between a zone frame's right chrome and the next column's
 *     half-out avatar (AVATAR_OVERHANG).
 *   - ELBOW_R: corner radius of every turn.
 *   - ARRIVAL_SPREAD: a report with several managers gets one arrival point
 *     per manager, this far apart and centred on top-centre, so each line
 *     keeps its own final drop (its own hover/click target).
 */
const AVATAR_OVERHANG = 26 // AgentTile's .gtile-avatar: 52px, centred on the tile's left edge
export const BUS_DROP = Math.round((ZONE_CHROME.bottom + GAP_Y - ZONE_CHROME.top) / 2)
export const LANE_X = Math.round((ZONE_CHROME.right + GAP_X - AVATAR_OVERHANG) / 2)
export const ELBOW_R = 8
export const ARRIVAL_SPREAD = 16

/**
 * SVG path through orthogonal waypoints with rounded corners. Repeated and
 * collinear waypoints are dropped first; each corner's radius is clamped to
 * half of its shorter neighbouring segment so short jogs stay well-formed.
 */
export function orthogonalPath(points, r = ELBOW_R) {
  const pts = []
  for (const p of points) {
    const last = pts[pts.length - 1]
    if (last && last.x === p.x && last.y === p.y) continue
    if (pts.length >= 2) {
      const prev = pts[pts.length - 2]
      if ((prev.x === last.x && last.x === p.x) || (prev.y === last.y && last.y === p.y)) {
        pts[pts.length - 1] = p
        continue
      }
    }
    pts.push(p)
  }
  if (pts.length === 0) return ''
  let d = `M ${pts[0].x} ${pts[0].y}`
  for (let i = 1; i < pts.length - 1; i++) {
    const p0 = pts[i - 1]
    const p1 = pts[i]
    const p2 = pts[i + 1]
    const lenIn = Math.abs(p1.x - p0.x) + Math.abs(p1.y - p0.y)
    const lenOut = Math.abs(p2.x - p1.x) + Math.abs(p2.y - p1.y)
    const k = Math.min(r, lenIn / 2, lenOut / 2)
    const ux = Math.sign(p1.x - p0.x)
    const uy = Math.sign(p1.y - p0.y)
    const vx = Math.sign(p2.x - p1.x)
    const vy = Math.sign(p2.y - p1.y)
    d += ` L ${p1.x - ux * k} ${p1.y - uy * k} Q ${p1.x} ${p1.y} ${p1.x + vx * k} ${p1.y + vy * k}`
  }
  const end = pts[pts.length - 1]
  if (pts.length > 1) d += ` L ${end.x} ${end.y}`
  return d
}

/**
 * Arrowhead polygon at the endpoint, oriented along the arrival axis.
 * Reporting lines always arrive from above (`vertical`, `s = 1`); the other
 * orientations are kept for callers drawing non-org arrows.
 */
export function arrowheadPath(bx, by, vertical, s) {
  if (vertical) {
    return `M ${bx} ${by} L ${bx - 4} ${by - s * 8} L ${bx + 4} ${by - s * 8} Z`
  }
  return `M ${bx} ${by} L ${bx - s * 8} ${by - 4} L ${bx - s * 8} ${by + 4} Z`
}

/** x of the vertical lane just right of column `c` (inside the gap). */
function laneRightOf(c) {
  return cellXY(c, 0)[0] + CELL_W + LANE_X
}

/**
 * Waypoints for one reporting line, manager cell `m` → report cell `r`,
 * arriving at `bx` on the report's top edge. Three shapes:
 *
 *   1. Report one row below, or further below with every cell in between in
 *      its column empty: trunk down to the bus, along the bus, straight drop.
 *   2. Report further below with a tile in the way: trunk, bus, then down the
 *      lane beside the report's column to the gap above its row, then in.
 *   3. Report on the same row or above (the layout is the user's, so this
 *      happens): trunk, bus, up the lane beside the manager's column to the
 *      gap above the report's row, then in from above. The line loops, which
 *      is the honest picture of an upside-down pair; Tidy / Group by dept
 *      keep it rare.
 */
function routePoints(m, r, bx, occupied) {
  const [mx0, my0] = cellXY(m.c, m.r)
  const [, ry0] = cellXY(r.c, r.r)
  const ax = mx0 + CELL_W / 2
  const ay = my0 + CELL_H
  const by = ry0
  const busY = ay + BUS_DROP
  const approachY = by - GAP_Y + BUS_DROP
  const start = [{ x: ax, y: ay }, { x: ax, y: busY }]

  if (r.r > m.r) {
    let blocked = false
    for (let row = m.r + 1; row < r.r; row++) {
      if (occupied.has(`${r.c},${row}`)) {
        blocked = true
        break
      }
    }
    if (!blocked) return [...start, { x: bx, y: busY }, { x: bx, y: by }]
    // Lane on the side of the report's column that faces the manager.
    const lane = m.c <= r.c ? laneRightOf(r.c - 1) : laneRightOf(r.c)
    return [...start, { x: lane, y: busY }, { x: lane, y: approachY }, { x: bx, y: approachY }, { x: bx, y: by }]
  }

  // Same row or above: detour up the lane on the report's side of the manager.
  const lane = r.c < m.c ? laneRightOf(m.c - 1) : laneRightOf(m.c)
  return [...start, { x: lane, y: busY }, { x: lane, y: approachY }, { x: bx, y: approachY }, { x: bx, y: by }]
}

/**
 * Reporting edges as world-space orthogonal paths, manager → report
 * (arrowhead at the report: direction IS the payload, so every edge carries
 * `ah`). Every edge leaves the manager's bottom-centre and enters the
 * report's top-centre (#2066); see `routePoints` for the three shapes.
 *
 * `d` is the full line. `hit` is the hover/click target: the line's tail
 * back to the last point where it runs along any other line (`ownTail`). An
 * only report gets its whole line; siblings that share a trunk, a bus or a
 * lane get everything after it. A hover or a click-to-remove therefore always
 * names one line, never an arbitrary sibling. `mid` sits on the final drop,
 * for the hover chip.
 *
 * Known limit: two managers on the same row whose reports sit in the gap
 * between them draw their buses at the same height, so those buses can
 * overlap for part of their run. Each line stays readable by its own trunk
 * and drop, and `hit` excludes the overlap.
 *
 * Obstacles are the placed agents and widget tiles only: a layout key left
 * behind by a deleted agent never forces a detour.
 * Edges whose endpoint isn't placed (dangling tag, filtered roster) are skipped.
 */
const segKey = (a, b) => (a.x === b.x ? `v${a.x}` : `h${a.y}`)

/**
 * The part of `pts` (a polyline ending at its report) that no other line
 * runs along: walk back from the end and stop at the first collinear overlap.
 * `lines` maps segKey → [{ lo, hi, id }] for every edge's segments.
 */
function ownTail(pts, id, lines) {
  const out = [pts[pts.length - 1]]
  for (let i = pts.length - 1; i > 0; i--) {
    const q = pts[i]
    const p = pts[i - 1]
    if (p.x === q.x && p.y === q.y) continue
    const along = p.x === q.x ? 'y' : 'x'
    const dir = Math.sign(p[along] - q[along])
    const segLo = Math.min(p[along], q[along])
    const segHi = Math.max(p[along], q[along])
    let stop = null
    for (const o of lines.get(segKey(p, q)) || []) {
      if (o.id === id) continue
      const lo = Math.max(o.lo, segLo)
      const hi = Math.min(o.hi, segHi)
      if (hi - lo < 1) continue // disjoint, or touching at a corner
      const near = dir > 0 ? lo : hi
      if (stop === null || (dir > 0 ? near < stop : near > stop)) stop = near
    }
    if (stop !== null) {
      if (stop !== q[along]) out.unshift(along === 'y' ? { x: q.x, y: stop } : { x: stop, y: q.y })
      return out
    }
    out.unshift(p)
  }
  return out
}

export function computeEdges(layout, agents) {
  const placed = new Set(agents.filter((a) => layout[a.name]).map((a) => a.name))
  const occupied = new Set(
    [...[...placed].map((n) => layout[n]), ...Object.values(nonAgentEntries(layout, agents))]
      .map((p) => `${p.c},${p.r}`)
  )
  const edges = []
  const routes = []
  const lines = new Map()
  for (const a of agents) {
    if (!placed.has(a.name)) continue
    const managers = managersOf(a).filter((m) => m !== a.name && placed.has(m))
    managers.forEach((manager, i) => {
      const rp = layout[a.name]
      const [rx0, ry0] = cellXY(rp.c, rp.r)
      const bx = rx0 + CELL_W / 2 + (i - (managers.length - 1) / 2) * ARRIVAL_SPREAD
      const by = ry0
      const pts = routePoints(layout[manager], rp, bx, occupied)
      const id = `${a.name}→${manager}`
      for (let k = 1; k < pts.length; k++) {
        const [p, q] = [pts[k - 1], pts[k]]
        if (p.x === q.x && p.y === q.y) continue
        const along = p.x === q.x ? 'y' : 'x'
        const key = segKey(p, q)
        if (!lines.has(key)) lines.set(key, [])
        lines.get(key).push({ lo: Math.min(p[along], q[along]), hi: Math.max(p[along], q[along]), id })
      }
      // The final drop: from the last turn into the report's top edge.
      const turn = pts[pts.length - 2]
      const edge = {
        id,
        manager,
        report: a.name,
        d: orthogonalPath(pts),
        hit: '',
        ah: arrowheadPath(bx, by, true, 1),
        mid: { x: bx, y: (turn.y + by) / 2 },
      }
      edges.push(edge)
      routes.push([edge, pts])
    })
  }
  for (const [edge, pts] of routes) edge.hit = orthogonalPath(ownTail(pts, edge.id, lines))
  return edges
}

/**
 * Edges bucketed for painting: dimmed first, then normal, then highlighted,
 * so a highlighted line is never painted over by a sibling that shares its
 * trunk or bus. Each tier is drawn as ONE translucent group, which keeps a
 * segment shared by several edges the same tone as an unshared one (per-path
 * opacity would stack and darken every shared trunk).
 * `classOf(edge)` returns 'hot', 'dim' or '' (the overlay's edgeClass).
 */
export function paintTiers(edges, classOf) {
  const tiers = { dim: [], base: [], hot: [] }
  for (const e of edges) {
    const cls = classOf(e)
    tiers[cls === 'hot' || cls === 'dim' ? cls : 'base'].push(e)
  }
  return ['dim', 'base', 'hot']
    .filter((cls) => tiers[cls].length > 0)
    .map((cls) => ({ cls, edges: tiers[cls] }))
}

function blockCols(n) {
  return n <= 2 ? n : n <= 6 ? 2 : 3
}

/**
 * One-shot "Group by department" arrange: department blocks on the same
 * lattice (largest first, unassigned agents last). No spacer cells — the
 * lattice gaps absorb each zone's frame chrome (ZONE_CHROME contract), so
 * blocks pack densely and the grid stays uniform. Output is a normal layout
 * map — fully hand-editable afterwards, exactly like Tidy.
 */
export function arrangeByDept(agents, meta, layout = null) {
  const m = meta || orgMeta(agents)
  const groups = new Map()
  for (const a of agents) {
    const d = deptOf(a, m) || ''
    if (!groups.has(d)) groups.set(d, [])
    groups.get(d).push(a.name)
  }
  for (const list of groups.values()) list.sort()
  const order = [...groups.entries()].sort((x, y) => {
    if (!x[0]) return 1
    if (!y[0]) return -1
    return y[1].length - x[1].length || x[0].localeCompare(y[0])
  })
  const MAX_COLS = 8
  // The blocks are packed on an empty lattice, then moved as one rigid block
  // under the info tiles (`blockOrigin`), so the tiles keep their cells
  // (ent#325 AC) and the departments sit centred beneath them. With no info
  // tiles the offset is zero and the layout is byte-identical to the
  // pre-ent#325 packing — pinned by a test.
  const cells = []
  let blockC = 0
  let blockR = 0
  let bandRows = 0
  for (const [, names] of order) {
    const cols = blockCols(names.length)
    const rows = Math.ceil(names.length / cols)
    if (blockC > 0 && blockC + cols > MAX_COLS) {
      blockC = 0
      blockR += bandRows
      bandRows = 0
    }
    names.forEach((n, i) => {
      cells.push([n, blockC + (i % cols), blockR + Math.floor(i / cols)])
    })
    blockC += cols
    bandRows = Math.max(bandRows, rows)
  }
  const out = nonAgentEntries(layout, agents)
  const o = blockOrigin(cells, out)
  for (const [n, c, r] of cells) out[n] = { c: c + o.c, r: r + o.r }
  return out
}

/**
 * Zone-aware Tidy: compact each department (and the unassigned group) into a
 * block anchored at its OWN current top-left — "clean up in place", unlike
 * arrangeByDept's canonical packing. Groups are laid down in reading order of
 * their anchors; a collision with an already-placed block resolves to the
 * nearest free cell, so the result is always collision-free and
 * deterministic for a given input.
 */
export function tidyByDept(layout, agents, meta) {
  const m = meta || orgMeta(agents)
  const groups = new Map()
  for (const a of agents) {
    if (!layout[a.name]) continue
    const d = deptOf(a, m) || ''
    if (!groups.has(d)) groups.set(d, [])
    groups.get(d).push(a.name)
  }
  const entries = [...groups.entries()].map(([dept, names]) => {
    let minC = Infinity
    let minR = Infinity
    for (const n of names) {
      const p = layout[n]
      if (p.c < minC) minC = p.c
      if (p.r < minR) minR = p.r
    }
    const ordered = [...names].sort(
      (x, y) => layout[x].r - layout[y].r || layout[x].c - layout[y].c
    )
    return { dept, names: ordered, minC, minR }
  })
  entries.sort((a, b) => a.minR - b.minR || a.minC - b.minC)
  // Seed with the info tiles (ent#325): preserved, and treated as obstacles
  // by the `nearestFreeCell` placement below.
  const out = nonAgentEntries(layout, agents)
  for (const g of entries) {
    const cols = blockCols(g.names.length)
    g.names.forEach((n, i) => {
      out[n] = nearestFreeCell(out, g.minC + (i % cols), g.minR + Math.floor(i / cols))
    })
  }
  return out
}

/**
 * Placement origin for a newcomer joining an existing department: the first
 * free cell scanning from just right of its zone's hull. Feeds
 * normalizeLayout's `originFor` hook; agents without a placed department
 * keep the default origin.
 */
export function newcomerOrigin(name, layout, agents, meta) {
  const m = meta || orgMeta(agents)
  const agent = agents.find((a) => a.name === name)
  if (!agent) return null
  const d = deptOf(agent, m)
  if (!d) return null
  const zones = computeZones(layout, agents, m)
  const zone = zones.find((z) => z.dept === d)
  if (!zone) return null
  return { c: zone.extent.maxC + 1, r: zone.anchor.r }
}

/* GAP re-export so the chrome-budget unit test pins the contract in one
   place: ZONE_CHROME must fit inside the lattice gaps. */
export { GAP_X, GAP_Y }

/**
 * The Grid on first load, before anyone has arranged it (trinity-enterprise#1416).
 *
 * A pure function of the roster, recomputed on every reconcile until the person
 * makes a gesture (drag, tidy, group) — from then on their saved layout wins
 * and newcomers are placed beside it as before. Shape:
 *
 *   row -1   info tiles, left to right in one row (directly above the agents —
 *            no empty band between them, which is what left a large gap before);
 *            with `tileCols`, rows of that many ending at row -1
 *   row  0+  the person's agents in department blocks, packed left to right:
 *              1. the block holding the core agents (`core`, in that order —
 *                 the Chief of Staff, then the Company Brain), which share one
 *                 named group and stand in one column, the Brain below;
 *              2. other named departments, largest first;
 *              3. agents in no department (e.g. one built in the first session)
 *                 — so a new agent lands next to the core pair, never on top of
 *                 it and never off screen;
 *            then one empty column, then the system agent(s): set apart.
 *
 * A core agent whose department tag has not arrived yet is still placed in the
 * first block, so the pair does not jump when the tags land a poll later.
 * Blocks wrap onto a new band past MAX_COLS like `arrangeByDept`.
 */
/**
 * The lead of a department on first load (trinity-enterprise#1446): the one
 * member that other members report to and that reports to no member itself.
 * None when no member, or more than one, is that.
 */
function groupLead(names, agents) {
  if (names.length < 2) return null
  const inGroup = new Set(names)
  const byName = new Map(agents.map((a) => [a.name, a]))
  const reports = new Map()
  const managed = new Set()
  for (const n of names) {
    for (const m of managersOf(byName.get(n) || {})) {
      if (!inGroup.has(m) || m === n) continue
      reports.set(m, (reports.get(m) || 0) + 1)
      managed.add(n)
    }
  }
  const tops = [...reports.keys()].filter((m) => !managed.has(m))
  return tops.length === 1 ? tops[0] : null
}

export function firstLoadLayout(agents, widgetKeys = [], meta = null, core = [], { tileCols = null } = {}) {
  const m = meta || orgMeta(agents)
  const coreNames = (core || []).filter((n) => agents.some((a) => a.name === n && !a.is_system))
  const CORE_GROUP = '\u0000core'
  let coreDept = null
  for (const n of coreNames) {
    const d = deptOf(agents.find((a) => a.name === n), m)
    if (d) { coreDept = d; break }
  }
  const groups = new Map()
  for (const a of agents) {
    if (a.is_system) continue
    let g = deptOf(a, m) || ''
    if (coreNames.includes(a.name) && (!g || g === coreDept)) g = CORE_GROUP
    else if (coreDept && g === coreDept) g = CORE_GROUP
    if (!groups.has(g)) groups.set(g, [])
    groups.get(g).push(a.name)
  }
  const rank = (n) => {
    const i = coreNames.indexOf(n)
    return i === -1 ? coreNames.length : i
  }
  for (const list of groups.values()) list.sort((x, y) => rank(x) - rank(y) || x.localeCompare(y))
  const order = [...groups.entries()].sort((x, y) => {
    if (x[0] === CORE_GROUP) return -1
    if (y[0] === CORE_GROUP) return 1
    if (!x[0]) return 1
    if (!y[0]) return -1
    return y[1].length - x[1].length || x[0].localeCompare(y[0])
  })

  const MAX_COLS = 8
  const out = {}
  let blockC = 0
  let blockR = 0
  let bandRows = 0
  for (const [g, names] of order) {
    // The core block is a column: the Chief of Staff on top, the Brain directly
    // below, so the reporting line is one short straight arrow down the gap
    // (#2066 lines leave a bottom and enter a top; side by side drew a loop).
    // Others in the core department fill further columns of the same height.
    const coreRows = g === CORE_GROUP ? Math.max(1, coreNames.length) : 0
    // trinity-enterprise#1446: a department with a lead (a built system
    // template: everyone else reports to it) puts the lead alone on the top
    // row and its reports below, so every line runs down, as on an org chart.
    // Its reports go three to a row from five up, so the block is wide rather
    // than tall and the board still reads with the assistant open. A lead that
    // reports to the Chief of Staff starts one row down, level with the Brain,
    // so that line runs down too.
    const lead = coreRows ? null : groupLead(names, agents)
    const rest = lead ? names.filter((n) => n !== lead) : names
    const drop = lead && coreNames.length && managersOf(agents.find((a) => a.name === lead) || {})
      .some((m) => coreNames.includes(m)) ? 1 : 0
    const cols = coreRows ? Math.ceil(names.length / coreRows)
      : lead && rest.length >= 5 ? 3 : Math.max(1, blockCols(rest.length))
    const rows = coreRows
      ? Math.min(coreRows, names.length)
      : (lead ? 1 + drop : 0) + Math.ceil(rest.length / cols)
    if (blockC > 0 && blockC + cols > MAX_COLS) {
      blockC = 0
      blockR += bandRows
      bandRows = 0
    }
    if (lead) out[lead] = { c: blockC, r: blockR + drop }
    const top = blockR + (lead ? 1 + drop : 0)
    ;(coreRows ? names : rest).forEach((n, i) => {
      out[n] = coreRows
        ? { c: blockC + Math.floor(i / coreRows), r: blockR + (i % coreRows) }
        : { c: blockC + (i % cols), r: top + Math.floor(i / cols) }
    })
    blockC += cols
    bandRows = Math.max(bandRows, rows)
  }

  const system = agents.filter((a) => a.is_system).map((a) => a.name).sort()
  if (system.length) {
    let c = blockC > 0 ? blockC + 1 : 0
    let r = blockR
    if (c + system.length > MAX_COLS && blockC > 0) {
      c = 0
      r = blockR + Math.max(bandRows, 1)
    }
    system.forEach((n, i) => { out[n] = { c: c + i, r } })
  }

  // One row of info tiles by default; `tileCols` (a narrow canvas, see
  // `firstLoadBoard`) wraps them into rows of that many, the last row
  // directly above the agents.
  const keys = widgetKeys || []
  const perRow = tileCols && tileCols > 0 ? tileCols : Math.max(1, keys.length)
  const tileRows = Math.ceil(keys.length / perRow)
  keys.forEach((k, i) => { out[k] = { c: i % perRow, r: Math.floor(i / perRow) - tileRows } })
  return out
}

/**
 * What the first view must keep clear of (trinity-enterprise#1416): FleetGrid's
 * own canvas overlays, as rectangles in canvas pixels. FleetGrid measures the
 * real ones (`getBoundingClientRect`); these defaults are their CSS positions
 * with the sizes measured in a real run of the page, used where nothing can be
 * measured (before the first paint, or under jsdom). They are corners, not
 * bands: the org toolbar and the Tiles button top-right, the zoom controls and
 * their readout bottom-left, the legend bottom-right (clear of the help button).
 *
 * `phone` (#5126): the window is narrower than 768 px (`GRID_PHONE_QUERY`, asked
 * of the window, never of `vw`: the canvas is also narrow beside an open
 * assistant panel, and nothing moves there). The zoom controls are then
 * top-left with the readout under them and the legend has its own row above
 * the app's corner button (`PHONE_CORNER`).
 */
export function firstViewObstacles(vw, vh, { phone = false } = {}) {
  if (phone) {
    const P = PHONE_CORNER
    const legendW = Math.min(LEGEND_FULL_W, vw - 2 * P.inset)
    const legendH = legendHeight(legendW < LEGEND_FULL_W ? 2 : 1)
    return [
      { x: vw - 16 - 295, y: 14, w: 295, h: 36 },   // .gv-orgctl (295: measured at 390)
      { x: vw - 16 - 60, y: 58, w: 60, h: 30 },     // .gv-tilesctl
      { x: P.inset, y: P.zoomTop, w: ZOOM_BOX.w, h: ZOOM_BOX.h },             // .gv-zoomctl
      { x: P.inset, y: P.zoomLevelTop, w: READOUT_BOX.w, h: READOUT_BOX.h },  // .gv-zoomlvl
      { x: P.inset, y: vh - P.legendBottom - legendH, w: legendW, h: legendH },   // .gv-legend
    ]
  }
  return [
    { x: vw - 16 - 270, y: 14, w: 270, h: 36 },   // .gv-orgctl
    { x: vw - 16 - 60, y: 58, w: 60, h: 30 },     // .gv-tilesctl
    { x: 14, y: vh - 14 - 86, w: 30, h: 86 },     // .gv-zoomctl
    { x: 50, y: vh - 18 - 20, w: 32, h: 20 },     // .gv-zoomlvl
    { x: vw - 84 - 320, y: vh - 14 - 30, w: 320, h: 30 },   // .gv-legend
  ]
}

/**
 * The Grid's corner at phone width (#5126).
 *
 * Below 768 px the app's own corner element (the assistant's button, or the
 * getting-started steps) has the bottom-left of the screen, so the Grid's
 * controls leave it. The query is Tailwind's `max-md:`, the width at which the
 * assistant's button leaves the top bar. It asks "not wide", so where it
 * cannot be answered (no `matchMedia`, a test stub answering no to everything)
 * the layout is the wide one.
 */
export const GRID_PHONE_QUERY = 'not all and (min-width: 768px)'

const ZOOM_BOX = { w: 30, h: 86 }       // three 28 px buttons, two rules, the border (measured)
const READOUT_BOX = { w: 33, h: 20 }    // "100%" (measured)

/**
 * Where the controls are drawn on a phone, in canvas pixels. One home: the
 * fit math above reads it, and FleetGrid hands it to its scoped CSS as
 * variables (`phoneCornerVars`), so the two cannot disagree.
 */
export const PHONE_CORNER = Object.freeze({
  inset: 14,                                        // left edge of the column, the legend and the banners
  zoomTop: 14,
  zoomLevelTop: 14 + ZOOM_BOX.h + 6,                // under the buttons
  bannerTop: 14 + ZOOM_BOX.h + 6 + READOUT_BOX.h + 8,   // under the readout too, and so under the org toolbar and Tiles
  legendBottom: 88,                                 // above the assistant's button (top edge 76) and the help button (80)
  legendRowGap: 4,
})

export function phoneCornerVars() {
  const P = PHONE_CORNER
  return {
    '--phone-inset': `${P.inset}px`,
    '--phone-zoom-top': `${P.zoomTop}px`,
    '--phone-zoomlvl-top': `${P.zoomLevelTop}px`,
    '--phone-banner-top': `${P.bannerTop}px`,
    '--phone-legend-bottom': `${P.legendBottom}px`,
    '--phone-legend-row-gap': `${P.legendRowGap}px`,
  }
}

// The legend: all four entries on one row measure 341 px. A row is the text's
// line (10.5 px at the page's 1.5 line height: 16) and the chrome is 6 + 6 of
// padding and the border: 30 px for one row, as measured.
const LEGEND_FULL_W = 341
const LEGEND_LINE = 16
const LEGEND_CHROME = 14
/** The legend's height when its entries take `rows` rows on a phone. */
export function legendHeight(rows = 1) {
  return LEGEND_CHROME + rows * LEGEND_LINE + (rows - 1) * PHONE_CORNER.legendRowGap
}

/**
 * Where the assistant's first-visit greeting sits on the Grid on a phone, from
 * the bottom of the screen: above the legend's row, with the legend wrapped to
 * two rows (every 360 px phone while reporting lines are shown), so its place
 * never depends on how the legend wrapped.
 */
export const PHONE_GREETING_BOTTOM = PHONE_CORNER.legendBottom + legendHeight(2) + 8

/** The zoom a new person can read the cards at (trinity-enterprise#1416). */
export const FIRST_VIEW_MIN_ZOOM = 0.7

/**
 * The view for the automatic first-load board (trinity-enterprise#1416).
 *
 * Frames the WHOLE board (every info tile, the core group, the other agents and
 * the system agent) inside the canvas, at the largest zoom (up to `zMax`) at
 * which no card sits under one of FleetGrid's overlays (`obstacles`), placed as
 * near the top-left as that allows (never centred: a centred fit left an empty
 * band above the board). Each card counts its avatar (`overhang`, hanging off
 * its left edge) and the Headquarters group's frame around it.
 * Returns `{ z, tx, ty }` for the world transform.
 */
export function firstLoadFit(layout, vw, vh, {
  obstacles = firstViewObstacles(vw, vh), margin = 14, clearance = 6,
  overhang = 28, zMax = 1.1, zMin = 0.15, step = 0.005, zones = [],
} = {}) {
  const cells = Object.values(layout || {})
  if (!cells.length) cells.push({ c: 0, r: 0 })
  const boxes = cells.map((p) => {
    const [x, y] = cellXY(p.c, p.r)
    return { x0: x - overhang, y0: y, x1: x + CELL_W + ZONE_CHROME.right, y1: y + CELL_H + ZONE_CHROME.bottom }
  })
  // trinity-enterprise#1446: a department's frame, its header band above the
  // top row of cards included, is framed with the cards, so the header is
  // never left above the canvas, under the toolbar.
  for (const z of zones || []) boxes.push({ x0: z.x, y0: z.y, x1: z.x + z.w, y1: z.y + z.h })
  const bx = Math.min(...boxes.map((b) => b.x0))
  const by = Math.min(...boxes.map((b) => b.y0))
  const keepOut = (obstacles || []).filter((o) => o && o.w > 0 && o.h > 0)
    .map((o) => ({ x0: o.x - clearance, y0: o.y - clearance, x1: o.x + o.w + clearance, y1: o.y + o.h + clearance }))
  // Where the board's top-left corner may go: the margin, or just past an overlay.
  const lefts = [...new Set([margin, ...keepOut.map((o) => o.x1)])].filter((v) => v >= margin && v < vw).sort((a, b) => a - b)
  const tops = [...new Set([margin, ...keepOut.map((o) => o.y1)])].filter((v) => v >= margin && v < vh).sort((a, b) => a - b)
  const fits = (z, left, top) => boxes.every((b) => {
    const r = { x0: left + (b.x0 - bx) * z, y0: top + (b.y0 - by) * z, x1: left + (b.x1 - bx) * z, y1: top + (b.y1 - by) * z }
    if (r.x1 > vw - margin || r.y1 > vh - margin) return false
    return keepOut.every((o) => r.x1 <= o.x0 || r.x0 >= o.x1 || r.y1 <= o.y0 || r.y0 >= o.y1)
  })
  for (let z = zMax; z >= zMin - 1e-9; z = Math.round((z - step) * 1000) / 1000) {
    for (const top of tops) {
      for (const left of lefts) {
        if (fits(z, left, top)) return { z, tx: left - bx * z, ty: top - by * z }
      }
    }
  }
  return { z: zMin, tx: margin - bx * zMin, ty: margin - by * zMin }
}

/**
 * The first-load board for this canvas (trinity-enterprise#1416). `build(cols)`
 * returns the arrangement with the info tiles `cols` to a row (null: one row).
 * One row while it can be read (`FIRST_VIEW_MIN_ZOOM` or more); on a canvas too
 * narrow for that (the assistant open beside it) the tiles go two to a row,
 * when that frames the board larger.
 */
export function firstLoadBoard(build, vw, vh, fitOptions = {}, agents = null) {
  const one = build(null)
  if (!vw || !vh) return one
  const z1 = firstLoadView(one, agents, vw, vh, fitOptions).z
  if (z1 >= FIRST_VIEW_MIN_ZOOM) return one
  const two = build(2)
  const z2 = firstLoadView(two, agents, vw, vh, fitOptions).z
  return z2 > z1 ? two : one
}

/**
 * Whether some agent sits in a department that is not the core agents' own: a
 * built system, which opens as the org chart (`orgChartBoard`, ent#1453).
 */
export function hasOwnDepartment(agents) {
  const m = orgMeta(agents)
  const depts = new Set(agents.filter((a) => !a.is_system).map((a) => deptOf(a, m)).filter(Boolean))
  return depts.size > 1
}

/**
 * The view of a first-load board (trinity-enterprise#1446): the whole board
 * (`firstLoadFit`), except on the org chart (ent#1453), where the info tiles and the
 * system agent sit in a row below every one of the person's agents: there,
 * when the whole board cannot be read, the person's agents are framed and
 * the row below is one scroll away. `agents` names who is a person's agent;
 * without it the whole board is framed, as before.
 */
export function firstLoadView(layout, agents, vw, vh, fitOptions = {}) {
  if (agents && !fitOptions.zones) fitOptions = { ...fitOptions, zones: computeZones(layout || {}, agents) }
  const whole = firstLoadFit(layout, vw, vh, fitOptions)
  if (!agents || whole.z >= FIRST_VIEW_MIN_ZOOM) return whole
  const people = new Set(agents.filter((a) => !a.is_system).map((a) => a.name))
  const mine = {}
  const others = []
  for (const [k, p] of Object.entries(layout || {})) {
    if (people.has(k)) mine[k] = p
    else others.push(p)
  }
  const rows = Object.values(mine).map((p) => p.r)
  if (!rows.length || !others.length || !others.every((p) => p.r > Math.max(...rows))) return whole
  const framed = firstLoadFit(mine, vw, vh, fitOptions)
  return framed.z > whole.z ? framed : whole
}

/**
 * The org chart (trinity-enterprise#1453): a top-down tree read from the
 * `reports-to-*` lines, on the same lattice.
 *
 *   - The Chief of Staff (`core[0]`) is the top of the tree; the Company Brain
 *     (`core[1]`, when it answers to the Chief or to nobody) stands directly
 *     under the Chief, as on the first-load board, so its line is one straight
 *     drop (#2066 lines leave a bottom and enter a top; side by side is a loop).
 *   - Everyone else stands one row under the person they report to, each
 *     parent over the middle of its children (the left one of the middle two,
 *     on the lattice, so the parent always stands over one of them).
 *   - Siblings stand in department groups, so a department is never split by
 *     another department's tiles.
 *   - With no Chief, the agents that report to nobody here (or to an agent
 *     that is not here) form the top row.
 *   - Agents with no line (no `reports-to-*` tag and nobody reporting to them)
 *     stand in a row of their own under the tree, each department clear of
 *     the others and under its own frame (`placeLoners`).
 *   - The info tiles and the system agent stand in a row below everything,
 *     like the column board of #1446, so `firstLoadView` frames the people.
 *
 * The lattice is 384px cells; a 1440x900 screen reads four columns at 70%. A
 * department whose reports are all leaves may therefore stand in rows of
 * `wraps[group]` (group = `<parent>|<department>`); a line into its second row
 * runs down the gap beside the column, never across a tile. `flip` mirrors
 * the order of the departments. `orgChartBoard` picks both for a canvas.
 */
function orgTree(agents, meta, core) {
  const m = meta || orgMeta(agents)
  const people = agents.filter((a) => !a.is_system)
  const byName = new Map(people.map((a) => [a.name, a]))
  const coreNames = (core || []).filter((n) => byName.has(n))
  const chief = coreNames[0] || null
  const parent = new Map()
  const names = people.map((a) => a.name).sort()
  const reaches = (from, to) => {
    const seen = new Set()
    for (let n = from; n && !seen.has(n); n = parent.get(n)) {
      if (n === to) return true
      seen.add(n)
    }
    return false
  }
  for (const n of names) {
    const p = managersOf(byName.get(n)).find((x) => x !== n && byName.has(x))
    if (p && !reaches(p, n)) parent.set(n, p)   // a loop is cut where it closes
  }
  const second = coreNames[1]
  const brain = chief && second && (!parent.has(second) || parent.get(second) === chief) ? second : null
  if (brain) parent.set(brain, chief)
  const children = new Map()
  for (const [n, p] of parent) {
    if (!children.has(p)) children.set(p, [])
    children.get(p).push(n)
  }
  const dept = (n) => deptOf(byName.get(n), m) || ''
  const size = (n) => 1 + (children.get(n) || []).reduce((s, k) => s + size(k), 0)
  const roots = []
  const loners = []
  for (const n of names) {
    if (parent.has(n)) continue
    const lined = n === chief || children.has(n) || managersOf(byName.get(n)).length > 0
    ;(lined ? roots : loners).push(n)
  }
  roots.sort((x, y) => (x === chief ? -1 : y === chief ? 1 : 0))
  return { chief, brain, children, roots, loners, dept, size }
}

/** Siblings in department groups: the larger first, then by name, no department last. */
function deptGroups(kids, t, flip) {
  const groups = new Map()
  for (const k of kids) {
    const d = t.dept(k)
    if (!groups.has(d)) groups.set(d, [])
    groups.get(d).push(k)
  }
  const weight = (list) => list.reduce((s, k) => s + t.size(k), 0)
  const order = [...groups.entries()].sort((x, y) => {
    if (!x[0] !== !y[0]) return x[0] ? -1 : 1
    return weight(y[1]) - weight(x[1]) || x[0].localeCompare(y[0])
  })
  if (flip) {
    const named = order.filter(([d]) => d)
    order.splice(0, named.length, ...named.reverse())
  }
  return order
}

/** The departments whose reports are all leaves, with how many: what may wrap. */
function leafGroups(t) {
  const out = []
  for (const [p, kids] of t.children) {
    const leaves = kids.filter((k) => !t.children.has(k) && k !== t.brain)
    const byDept = new Map()
    for (const k of leaves) byDept.set(t.dept(k), (byDept.get(t.dept(k)) || 0) + 1)
    for (const [d, n] of byDept) if (n > 1) out.push({ id: `${p}|${d}`, n })
  }
  return out.sort((a, b) => a.id.localeCompare(b.id))
}

export function orgChartLayout(agents, widgetKeys = [], meta = null, core = [], { wraps = {}, flip = false } = {}) {
  const t = orgTree(agents, meta, core)
  // A block: { w, h, cells: [[name, c, r]] }, its top-left at 0,0.
  const side = (blocks) => {
    const cells = []
    let w = 0
    let h = 0
    for (const b of blocks) {
      for (const [n, c, r] of b.cells) cells.push([n, c + w, r])
      w += b.w
      h = Math.max(h, b.h)
    }
    return { w, h, cells }
  }
  const leafBlock = (names, cols) => ({
    w: cols,
    h: Math.ceil(names.length / cols),
    cells: names.map((n, i) => [n, i % cols, Math.floor(i / cols)]),
  })
  const block = (n) => {
    const kids = (t.children.get(n) || []).filter((k) => k !== t.brain)
    const pieces = []
    for (const [d, list] of deptGroups(kids, t, flip)) {
      const inner = list.filter((k) => t.children.has(k)).sort()
      const leaves = list.filter((k) => !t.children.has(k)).sort()
      const cols = Math.max(1, Math.min(leaves.length, wraps[`${n}|${d}`] || leaves.length))
      pieces.push(side([...inner.map(block), ...(leaves.length ? [leafBlock(leaves, cols)] : [])]))
    }
    if (n === t.chief && t.brain) {
      // The Brain goes in the middle of the row under the Chief, the Chief over it.
      const total = pieces.reduce((s, b) => s + b.w, 0)
      let at = 0
      let best = Infinity
      for (let i = 0, x = 0; i <= pieces.length; x += (pieces[i] ? pieces[i].w : 0), i++) {
        const off = Math.abs(x - total / 2)
        if (off < best) { best = off; at = i }
      }
      pieces.splice(at, 0, { w: 1, h: 1, cells: [[t.brain, 0, 0]] })
    }
    if (!pieces.length) return { w: 1, h: 1, cells: [[n, 0, 0]] }
    const row = side(pieces)
    const pc = n === t.chief && t.brain
      ? row.cells.find(([x]) => x === t.brain)[1]
      : Math.floor((row.w - 1) / 2)
    return { w: row.w, h: 1 + row.h, cells: [[n, pc, 0], ...row.cells.map(([x, c, r]) => [x, c, r + 1])] }
  }
  const tree = side(deptGroups(t.roots, t, flip).flatMap(([, list]) => list.map(block)))
  const out = {}
  for (const [n, c, r] of tree.cells) out[n] = { c, r }
  // No line: rows of their own under the tree, one clear block per department (placeLoners).
  let below = tree.h
  if (t.loners.length) below = placeLoners(out, t, tree.h, Math.max(tree.w, 4))
  const keys = widgetKeys || []
  keys.forEach((k, i) => { out[k] = { c: i, r: below } })
  const system = agents.filter((a) => a.is_system).map((a) => a.name).sort()
  system.forEach((n, i) => { out[n] = { c: (keys.length ? keys.length + 1 : 0) + i, r: below } })
  return out
}

/**
 * The agents with no line, placed into `out` from row `top` (trinity-enterprise#1453).
 * A department's frame is the hull of ALL its agents, the tree's included, so
 * a no-line agent placed blindly stretches its department's frame over
 * whatever stands between. Each group (a department, or none) is one block:
 *   - never beside another group's agent (a free column between them);
 *   - never inside another department's frame;
 *   - never stretching its own frame over an agent of another department or none.
 * Departments that already have a frame in the tree go first (they have the
 * fewest places to stand: under their frame), the rest fill around them.
 * Where no place keeps a frame clean (the tree itself interleaves that
 * department with another), the group still stands clear of its neighbours.
 * Returns the first row under the no-line agents.
 */
function placeLoners(out, t, top, per) {
  const groups = deptGroups(t.loners, t, false).map(([d, l]) => [d, [...l].sort()])
  const framed = (d) => d && Object.keys(out).some((n) => t.dept(n) === d)
  groups.sort((x, y) => (framed(y[0]) ? 1 : 0) - (framed(x[0]) ? 1 : 0))
  const taken = new Map()
  for (const [n, p] of Object.entries(out)) taken.set(`${p.c},${p.r}`, n)
  const hull = (d, extra = []) => {
    const cells = Object.keys(out).filter((n) => t.dept(n) === d).map((n) => out[n]).concat(extra)
    if (!cells.length) return null
    return {
      c0: Math.min(...cells.map((p) => p.c)), c1: Math.max(...cells.map((p) => p.c)),
      r0: Math.min(...cells.map((p) => p.r)), r1: Math.max(...cells.map((p) => p.r)),
    }
  }
  const inside = (h, p) => h && p.c >= h.c0 && p.c <= h.c1 && p.r >= h.r0 && p.r <= h.r1
  const depts = () => new Set(Object.keys(out).map((n) => t.dept(n)).filter(Boolean))
  const span = t.loners.length * 2 + per
  for (const [d, list] of groups) {
    const cellsAt = (c, r, cols) => list.map((_, i) => ({ c: c + (i % cols), r: r + Math.floor(i / cols) }))
    const clear = (cells) => cells.every((p) => !taken.has(`${p.c},${p.r}`) &&
      [-1, 1].every((dx) => {
        const n = taken.get(`${p.c + dx},${p.r}`)
        return !n || (t.dept(n) || '') === d
      }))
    const clean = (cells) => {
      for (const e of depts()) {
        if (e !== d && cells.some((p) => inside(hull(e), p))) return false
      }
      if (!d) return true
      const h = hull(d, cells)
      return Object.keys(out).every((n) => t.dept(n) === d || !inside(h, out[n]))
    }
    let at = null
    let fallback = null
    // One row as wide as it needs (up to the tree's width), then narrower and
    // taller (a frame in the tree may be narrower than the group); within the
    // tree's width first, then past it; row by row from the top.
    for (let cols = Math.min(list.length, per); cols >= 1 && !at; cols--) {
      for (const [lo, hi] of [[0, per - cols], [per - cols + 1, span]]) {
        for (let r = top; r <= top + t.loners.length && !at; r++) {
          for (let c = lo; c <= hi && !at; c++) {
            const cells = cellsAt(c, r, cols)
            if (!clear(cells)) continue
            if (!fallback) fallback = cells
            if (clean(cells)) at = cells
          }
        }
        if (at) break
      }
    }
    list.forEach((n, i) => {
      const p = (at || fallback)[i]
      out[n] = { c: p.c, r: p.r }
      taken.set(`${p.c},${p.r}`, n)
    })
  }
  return Math.max(...t.loners.map((n) => out[n].r)) + 1
}

/** How many lines a choice bends (a leaf past the first row of its wrapped group). */
function bentLines(groups, wraps) {
  return groups.reduce((s, g) => s + g.n - Math.min(g.n, wraps[g.id] || g.n), 0)
}

/**
 * The org chart for this canvas (trinity-enterprise#1453): of the ways the
 * leaf departments may wrap (and the departments' order, mirrored or not), the
 * one that reads at FIRST_VIEW_MIN_ZOOM with the fewest bent lines; when none
 * does, the one framed largest. Without a canvas, the tree with no wraps.
 */
export function orgChartBoard(agents, widgetKeys = [], meta = null, core = [], vw = 0, vh = 0, fitOptions = {}) {
  const build = (o) => orgChartLayout(agents, widgetKeys, meta, core, o)
  if (!vw || !vh) return build({})
  const groups = leafGroups(orgTree(agents, meta, core))
  let combos = [{}]
  const total = groups.reduce((p, g) => p * g.n, 1)
  for (const g of groups) {
    const ks = total <= 256 ? Array.from({ length: g.n }, (_, i) => i + 1) : [g.n, Math.ceil(g.n / 2), 1]
    combos = combos.flatMap((w) => ks.map((k) => ({ ...w, [g.id]: k })))
  }
  let best = null
  for (const wraps of combos) {
    for (const flip of [false, true]) {
      const layout = build({ wraps, flip })
      const z = firstLoadView(layout, agents, vw, vh, fitOptions).z
      const reads = z >= FIRST_VIEW_MIN_ZOOM - 1e-9
      const bent = bentLines(groups, wraps)
      const better = !best ||
        (reads !== best.reads ? reads
          : reads ? bent < best.bent || (bent === best.bent && z > best.z)
          : z > best.z || (z === best.z && bent < best.bent))
      if (better) best = { layout, z, reads, bent }
    }
  }
  return best.layout
}
