/**
 * Workflow diagram layout (trinity-enterprise#1551) — a pure function, no
 * dependency, no DOM.
 *
 * Input: the steps in their declared order. Each step is
 *   { key, after: [key, …], …anything else }
 * where `after` names the steps it runs after. Keys are internal handles and
 * are never rendered.
 *
 * Rules:
 *   - column = the longest path to the step over `after` (a step with nothing
 *     before it is column 0);
 *   - order within a column = declared position;
 *   - an edge that skips columns gets a pass-through slot in every column it
 *     crosses, ordered after that column's real steps, so the line never runs
 *     under a card;
 *   - between two columns the edges are drawn as in the approved mockup: a
 *     stub out of each source, one vertical trunk, one arrow into each target.
 *     A one-to-one edge on the same row is a single straight arrow.
 *
 * Output (all numbers in px, origin top-left):
 *   {
 *     width, height, columns, cardW, colGap,   // cardW/colGap: as fitted to `available`
 *     nodes:  [{ key, step, col, row, x, y, w, h, cy }],
 *     passes: [{ from, to, col, x, y, w, cy }],         // pass-through slots
 *     lines:  [{ kind: 'stub'|'trunk'|'arrow'|'through', x1, y1, x2, y2, from?, to? }],
 *     edges:  [{ from, to }],                            // the logical edges
 *   }
 */

export const CARD_W = 168
export const CARD_H = 84
export const COL_GAP = 48
export const ROW_PITCH = 120
// Room above the first row for a count pill that sits on a card's top edge.
export const PAD_TOP = 14
const LANE_STEP = 6
// Fitting a wide flow into the width it has: the gaps shrink first, down to
// MIN_GAP (room for a stub, a trunk and an arrow head), then the cards, down
// to MIN_CARD_W; past that the diagram keeps those sizes and scrolls.
export const MIN_GAP = 24
export const MIN_CARD_W = 128

/** Card width and column gap for `columns` columns in `available` px (0 = not measured). */
export function fitColumns(columns, available) {
  const full = columns * CARD_W + Math.max(0, columns - 1) * COL_GAP
  if (!available || columns < 2 || full <= available) return { cardW: CARD_W, colGap: COL_GAP }
  const gap = Math.floor((available - columns * CARD_W) / (columns - 1))
  if (gap >= MIN_GAP) return { cardW: CARD_W, colGap: gap }
  const cardW = Math.max(MIN_CARD_W, Math.floor((available - (columns - 1) * MIN_GAP) / columns))
  return { cardW, colGap: MIN_GAP }
}

export function layoutWorkflow(steps, { available = 0 } = {}) {
  const list = Array.isArray(steps) ? steps.filter((s) => s && s.key != null) : []
  const index = new Map()
  list.forEach((s, i) => {
    if (!index.has(s.key)) index.set(s.key, i)
  })
  const uniq = list.filter((s, i) => index.get(s.key) === i)

  // Logical edges, de-duplicated, unknown or self predecessors dropped.
  const edges = []
  const seen = new Set()
  for (const s of uniq) {
    for (const p of Array.isArray(s.after) ? s.after : []) {
      if (!index.has(p) || p === s.key) continue
      const id = `${p}\u0000${s.key}`
      if (seen.has(id)) continue
      seen.add(id)
      edges.push({ from: p, to: s.key })
    }
  }

  // Longest path over a topological order (Kahn). Steps left over by a cycle
  // go one column past everything placed, in declared order, and their
  // cyclic edges are not drawn — a bad definition still renders every step.
  const preds = new Map(uniq.map((s) => [s.key, []]))
  const succs = new Map(uniq.map((s) => [s.key, []]))
  for (const e of edges) {
    preds.get(e.to).push(e.from)
    succs.get(e.from).push(e.to)
  }
  const indeg = new Map(uniq.map((s) => [s.key, preds.get(s.key).length]))
  const col = new Map()
  const queue = uniq.filter((s) => indeg.get(s.key) === 0).map((s) => s.key)
  while (queue.length) {
    const k = queue.shift()
    const c = Math.max(-1, ...preds.get(k).map((p) => col.get(p) ?? -1)) + 1
    col.set(k, c)
    for (const n of succs.get(k)) {
      indeg.set(n, indeg.get(n) - 1)
      if (indeg.get(n) === 0) queue.push(n)
    }
  }
  const maxPlaced = Math.max(-1, ...col.values())
  for (const s of uniq) if (!col.has(s.key)) col.set(s.key, maxPlaced + 1)
  const drawn = edges.filter((e) => col.get(e.to) > col.get(e.from))

  const columns = uniq.length ? Math.max(...col.values()) + 1 : 0

  // Column membership: real steps in declared order, then pass-through slots.
  const members = Array.from({ length: columns }, () => [])
  for (const s of uniq) members[col.get(s.key)].push({ kind: 'node', key: s.key, step: s })
  const chains = []
  for (const e of drawn) {
    const a = col.get(e.from)
    const b = col.get(e.to)
    const chain = [{ kind: 'node', key: e.from }]
    for (let c = a + 1; c < b; c++) {
      const slot = { kind: 'pass', from: e.from, to: e.to, col: c }
      members[c].push(slot)
      chain.push(slot)
    }
    chain.push({ kind: 'node', key: e.to })
    chains.push(chain)
  }
  for (let c = 0; c < columns; c++) {
    const nodes = members[c].filter((m) => m.kind === 'node')
    const passes = members[c]
      .filter((m) => m.kind === 'pass')
      .sort((p, q) => index.get(p.from) - index.get(q.from) || index.get(p.to) - index.get(q.to))
    members[c] = [...nodes, ...passes]
  }

  // Geometry: each column is centred on the tallest one.
  const { cardW, colGap } = fitColumns(columns, available)
  const tallest = Math.max(0, ...members.map((m) => m.length))
  const colX = (c) => c * (cardW + colGap)
  const nodes = []
  const passes = []
  const byKey = new Map()
  members.forEach((m, c) => {
    const offset = ((tallest - m.length) * ROW_PITCH) / 2
    m.forEach((item, row) => {
      const y = PAD_TOP + offset + row * ROW_PITCH
      const cy = y + CARD_H / 2
      if (item.kind === 'node') {
        const n = { key: item.key, step: item.step, col: c, row, x: colX(c), y, w: cardW, h: CARD_H, cy }
        nodes.push(n)
        byKey.set(item.key, n)
      } else {
        Object.assign(item, { x: colX(c), y, w: cardW, cy })
        passes.push({ from: item.from, to: item.to, col: c, x: item.x, y, w: cardW, cy })
      }
    })
  })

  const anchor = (m) => (m.kind === 'node' ? byKey.get(m.key) : m)
  const lines = []
  for (const p of passes) {
    lines.push({ kind: 'through', x1: p.x, y1: p.cy, x2: p.x + p.w, y2: p.cy, from: p.from, to: p.to })
  }

  // Gutter segments: each hop of each chain lands in the gutter after its
  // left end's column. Group per gutter into connected components; each
  // component is one stub/trunk/arrow bundle.
  const gutters = Array.from({ length: Math.max(0, columns - 1) }, () => [])
  for (const chain of chains) {
    for (let i = 0; i < chain.length - 1; i++) {
      const left = anchor(chain[i])
      const right = anchor(chain[i + 1])
      gutters[left.col].push({ left, right, from: chain[0].key, to: chain[chain.length - 1].key })
    }
  }
  gutters.forEach((hops, g) => {
    if (!hops.length) return
    const xLeft = colX(g) + cardW
    const mid = xLeft + colGap / 2
    const xRight = colX(g + 1)
    // Union-find over the endpoints in this gutter.
    const parent = new Map()
    const id = (a, side) => `${side}:${a.x},${a.cy}`
    const find = (k) => {
      while (parent.get(k) !== k) k = parent.get(k)
      return k
    }
    for (const h of hops) {
      for (const k of [id(h.left, 'L'), id(h.right, 'R')]) if (!parent.has(k)) parent.set(k, k)
      parent.set(find(id(h.left, 'L')), find(id(h.right, 'R')))
    }
    const groups = new Map()
    for (const h of hops) {
      const root = find(id(h.left, 'L'))
      if (!groups.has(root)) groups.set(root, [])
      groups.get(root).push(h)
    }
    const comps = [...groups.values()].map((hs) => {
      const ys = hs.flatMap((h) => [h.left.cy, h.right.cy])
      return { hs, top: Math.min(...ys), bottom: Math.max(...ys) }
    })
    comps.sort((a, b) => a.top - b.top)
    // Overlapping components get their own lane so two bundles never share a trunk.
    const lanes = []
    for (const comp of comps) {
      let lane = 0
      while (lanes[lane] != null && lanes[lane] >= comp.top) lane++
      lanes[lane] = comp.bottom
      comp.lane = lane
    }
    for (const comp of comps) {
      const shift = comp.lane ? (comp.lane % 2 ? 1 : -1) * Math.ceil(comp.lane / 2) * LANE_STEP : 0
      const tx = mid + shift
      const lefts = uniqBy(comp.hs.map((h) => h.left), (a) => a.cy)
      const rights = uniqBy(comp.hs.map((h) => h.right), (a) => a.cy)
      const first = comp.hs[0]
      if (comp.top === comp.bottom) {
        lines.push({ kind: 'arrow', x1: xLeft, y1: comp.top, x2: xRight, y2: comp.top, from: first.from, to: first.to })
        continue
      }
      for (const l of lefts) lines.push({ kind: 'stub', x1: xLeft, y1: l.cy, x2: tx, y2: l.cy })
      lines.push({ kind: 'trunk', x1: tx, y1: comp.top, x2: tx, y2: comp.bottom })
      for (const r of rights) {
        const h = comp.hs.find((x) => x.right.cy === r.cy)
        lines.push({ kind: 'arrow', x1: tx, y1: r.cy, x2: xRight, y2: r.cy, from: h.from, to: h.to })
      }
    }
  })

  const width = columns ? colX(columns - 1) + cardW : 0
  const height = tallest ? PAD_TOP + (tallest - 1) * ROW_PITCH + CARD_H + 4 : 0
  return { width, height, columns, cardW, colGap, nodes, passes, lines, edges: drawn }
}

function uniqBy(arr, f) {
  const out = []
  const seen = new Set()
  for (const a of arr) {
    const k = f(a)
    if (seen.has(k)) continue
    seen.add(k)
    out.push(a)
  }
  return out
}
