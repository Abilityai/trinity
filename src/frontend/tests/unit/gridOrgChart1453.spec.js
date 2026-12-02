/**
 * The Grid shows a built team as an org chart (trinity-enterprise#1453).
 *
 * Driven with the tags the instance's builder writes (#1446) for the three
 * ready system templates of tandem-standard (fb03ce1): `agency` and
 * `recruitment` (a front door with two reports, four desks) and
 * `professional-services` (a front door with one report, three desks). Every
 * agent nobody hands work to reports to the Chief of Staff.
 *
 * Measured on the lattice (384x216 cells), 1440x900 screen: the agency's nine
 * read at 71.5% with the assistant closed (1377x789 canvas) and 59.5% with it
 * open (1041x789). A tree of nine on this lattice cannot reach 70% open: the
 * Chief has six reports, so its row is at least three columns wide with the
 * desks and requests stacked, five rows tall.
 */
import { describe, it, expect } from 'vitest'
import {
  orgChartLayout, orgChartBoard, firstLoadView, computeZones, computeEdges, orgMeta, deptOf,
  FIRST_VIEW_MIN_ZOOM, firstViewObstacles, ZONE_CHROME,
} from '@/utils/gridOrg'
import { cellXY, CELL_W, CELL_H } from '@/utils/gridLayout'

const SYSTEM = { name: 'trinity-system', is_system: true, tags: [] }
const CHIEF = { name: 'corbin', tags: ['dept-headquarters'] }
const BRAIN = { name: 'cornelius', tags: ['dept-headquarters', 'reports-to-corbin'] }
const CORE = ['corbin', 'cornelius']
const TILES = ['widget:fleet-summary', 'widget:capacity', 'widget:subscriptions']
const built = (p, requests, desks) => [
  ...requests.map((k) => ({ name: `${p}-${k}`, tags: ['dept-requests', k === 'front-door' ? 'reports-to-corbin' : `reports-to-${p}-front-door`] })),
  ...desks.map((k) => ({ name: `${p}-${k}`, tags: ['dept-desks', 'reports-to-corbin'] })),
]
const TEMPLATES = {
  agency: built('agency', ['front-door', 'research', 'data-sourcing'], ['sales', 'delivery', 'content', 'finance']),
  recruitment: built('recruitment', ['front-door', 'research', 'data-sourcing'], ['sales', 'hiring', 'legal', 'finance']),
  'professional-services': built('ps', ['front-door', 'research'], ['sales', 'delivery', 'finance']),
}
const roster = (system) => [SYSTEM, BRAIN, CHIEF, ...system]
const CLOSED = [1377, 789]
const OPEN = [1041, 789]
const board = (r, [w, h], core = CORE) => orgChartBoard(r, TILES, orgMeta(r), core, w, h)

/** The orthogonal polyline of an edge's `d` (M/L end points and Q corners). */
function polyline(d) {
  const nums = d.replace(/[MLQ]/g, ' ').trim().split(/\s+/).map(Number)
  const pts = []
  for (let i = 0; i < nums.length; i += 2) pts.push({ x: nums[i], y: nums[i + 1] })
  return pts
}
/** Whether a segment runs through a tile's inside (touching its edge is not crossing). */
function crosses(p, q, layout, names) {
  return names.some((n) => {
    const [x, y] = cellXY(layout[n].c, layout[n].r)
    const x0 = Math.min(p.x, q.x), x1 = Math.max(p.x, q.x), y0 = Math.min(p.y, q.y), y1 = Math.max(p.y, q.y)
    return x1 > x + 1 && x0 < x + CELL_W - 1 && y1 > y + 1 && y0 < y + CELL_H - 1
  })
}

describe('the org chart of a built system (ent#1453)', () => {
  it('agency: readable at 70% with the assistant closed; open measured at 59.5%', () => {
    const r = roster(TEMPLATES.agency)
    expect(firstLoadView(board(r, CLOSED), r, ...CLOSED).z).toBeGreaterThanOrEqual(FIRST_VIEW_MIN_ZOOM)
    expect(firstLoadView(board(r, OPEN), r, ...OPEN).z).toBeGreaterThanOrEqual(0.595)
  })

  it('agency: the Chief on top, the Brain straight under it, everyone else one row under their manager', () => {
    const r = roster(TEMPLATES.agency)
    const l = board(r, CLOSED)
    expect(l.corbin.r).toBe(0)
    expect(l.cornelius).toEqual({ c: l.corbin.c, r: 1 })
    for (const k of ['front-door', 'sales', 'delivery', 'content', 'finance']) expect(l[`agency-${k}`].r, k).toBeGreaterThanOrEqual(1)
    for (const k of ['research', 'data-sourcing']) expect(l[`agency-${k}`].r, k).toBeGreaterThan(l['agency-front-door'].r)
    // Four columns: the width a 1440x900 screen reads at 70%.
    const cols = new Set(Object.entries(l).filter(([k]) => r.some((a) => a.name === k && !a.is_system)).map(([, p]) => p.c))
    expect(Math.max(...cols) - Math.min(...cols) + 1).toBe(4)
  })

  it('agency: with room, the strict tree: every report exactly one row under its manager, each parent over its children', () => {
    const r = roster(TEMPLATES.agency)
    const l = orgChartLayout(r, TILES, orgMeta(r), CORE)
    for (const a of r.filter((x) => !x.is_system && x.name !== 'corbin')) {
      const m = a.tags.find((t) => t.startsWith('reports-to-')).slice('reports-to-'.length)
      expect(l[a.name].r, a.name).toBe(l[m].r + 1)
    }
    const kids = r.filter((a) => a.tags.includes('reports-to-agency-front-door')).map((a) => l[a.name].c)
    expect(Math.abs(l['agency-front-door'].c - (Math.min(...kids) + Math.max(...kids)) / 2)).toBeLessThanOrEqual(0.5)
    expect(kids).toContain(l['agency-front-door'].c)        // over one of them: one line is a straight drop
    // The Chief stands over the Brain, and the Brain between two departments
    // (never inside one), at the boundary nearest the middle: the desks are
    // four wide and the requests two, so column 4 of 0..6.
    const desks = ['sales', 'delivery', 'content', 'finance'].map((k) => l[`agency-${k}`].c)
    const requests = ['front-door', 'research', 'data-sourcing'].map((k) => l[`agency-${k}`].c)
    expect(l.corbin.c).toBe(l.cornelius.c)
    expect(Math.max(...desks) < l.cornelius.c && l.cornelius.c < Math.min(...requests)).toBe(true)
    expect(l.cornelius.c).toBe(4)
  })

  for (const [name, system] of Object.entries(TEMPLATES)) {
    for (const [label, size] of [['closed', CLOSED], ['open', OPEN]]) {
      it(`${name}, assistant ${label}: every line runs down and crosses no tile`, () => {
        const r = roster(system)
        const l = board(r, size)
        const names = r.map((a) => a.name)
        const edges = computeEdges(l, r)
        expect(edges.length).toBe(1 + system.length)
        for (const e of edges) {
          expect(l[e.report].r, e.id).toBeGreaterThan(l[e.manager].r)
          const pts = polyline(e.d)
          for (let i = 1; i < pts.length; i++) {
            expect(crosses(pts[i - 1], pts[i], l, names), `${e.id} segment ${i}`).toBe(false)
          }
        }
      })

      it(`${name}, assistant ${label}: one zone per department, none split by another's tiles`, () => {
        const r = roster(system)
        const l = board(r, size)
        const meta = orgMeta(r)
        const zones = computeZones(l, r, meta)
        expect(zones.map((z) => z.dept).sort()).toEqual(['desks', 'headquarters', 'requests'])
        for (const z of zones) {
          for (const a of r.filter((x) => !x.is_system && deptOf(x, meta) !== z.dept)) {
            const [x, y] = cellXY(l[a.name].c, l[a.name].r)
            const inside = x + CELL_W > z.x && x < z.x + z.w && y + CELL_H > z.y && y < z.y + z.h
            expect(inside, `${a.name} inside ${z.dept}`).toBe(false)
          }
        }
      })
    }
  }

  it('the other two templates read at 70% with the assistant closed', () => {
    for (const name of ['recruitment', 'professional-services']) {
      const r = roster(TEMPLATES[name])
      expect(firstLoadView(board(r, CLOSED), r, ...CLOSED).z, name).toBeGreaterThanOrEqual(FIRST_VIEW_MIN_ZOOM)
    }
  })

  it('puts the info tiles and the system agent in a row under every agent', () => {
    const r = roster(TEMPLATES.agency)
    const l = board(r, CLOSED)
    const lowest = Math.max(...r.filter((a) => !a.is_system).map((a) => l[a.name].r))
    for (const k of [...TILES, 'trinity-system']) expect(l[k].r, k).toBe(lowest + 1)
  })

  it('with no Chief of Staff, the leads form the top row', () => {
    const r = [SYSTEM, ...TEMPLATES.agency]
    const l = board(r, CLOSED, [])
    for (const k of ['front-door', 'sales', 'delivery', 'content', 'finance']) expect(l[`agency-${k}`].r, k).toBe(0)
    for (const k of ['research', 'data-sourcing']) expect(l[`agency-${k}`].r, k).toBeGreaterThan(0)
    // The Brain without the Chief is a lead like any other.
    const withBrain = [SYSTEM, BRAIN, ...TEMPLATES.agency]
    expect(board(withBrain, CLOSED, CORE).cornelius.r).toBe(0)
  })

  it('agents with no line stand in a row of their own under the tree', () => {
    const lone = [{ name: 'zed', tags: [] }, { name: 'amy', tags: ['dept-desks'] }]
    const r = [...roster(TEMPLATES.agency), ...lone]
    const l = board(r, CLOSED)
    const tree = r.filter((a) => !a.is_system && !lone.includes(a)).map((a) => l[a.name].r)
    expect(l.amy.r).toBe(Math.max(...tree) + 1)
    expect(l.zed.r).toBe(l.amy.r)
    expect(l['widget:fleet-summary'].r).toBe(l.amy.r + 1)
  })

  describe('in the row of agents with no line, a department frame covers only its own agents', () => {
    /** Every agent framed by a department it is not in (none counts as not in). */
    const strays = (l, r) => {
      const meta = orgMeta(r)
      const out = []
      for (const z of computeZones(l, r, meta)) {
        for (const a of r.filter((x) => !x.is_system && deptOf(x, meta) !== z.dept)) {
          const [x, y] = cellXY(l[a.name].c, l[a.name].r)
          if (x + CELL_W > z.x && x < z.x + z.w && y + CELL_H > z.y && y < z.y + z.h) out.push(`${a.name} in ${z.dept}`)
        }
      }
      return out
    }
    /** Two agents of different groups (a department, or none) side by side in the no-line row. */
    const touching = (l, r, names) => {
      const meta = orgMeta(r)
      const out = []
      for (const a of names) {
        for (const b of names) {
          if (a < b && l[a].r === l[b].r && Math.abs(l[a].c - l[b].c) === 1 &&
            (deptOf(r.find((x) => x.name === a), meta) || '') !== (deptOf(r.find((x) => x.name === b), meta) || '')) out.push(`${a}|${b}`)
        }
      }
      return out
    }
    const CASES = {
      // The validation's repro: a desk with no line beside an untagged agent.
      'a desk beside an untagged agent': [{ name: 'zed', tags: [] }, { name: 'amy', tags: ['dept-desks'] }],
      'two departments and none': [
        { name: 'amy', tags: ['dept-desks'] }, { name: 'bo', tags: ['dept-desks'] },
        { name: 'cy', tags: ['dept-requests'] }, { name: 'dee', tags: ['dept-ops'] },
        { name: 'eve', tags: ['dept-ops'] }, { name: 'zed', tags: [] }, { name: 'zoe', tags: [] },
      ],
      'more desks than the tree is wide': Array.from({ length: 7 }, (_, i) => ({ name: `d${i}`, tags: ['dept-desks'] }))
        .concat([{ name: 'zed', tags: [] }]),
    }
    for (const [label, lone] of Object.entries(CASES)) {
      for (const [w, size] of [['closed', CLOSED], ['open', OPEN], ['no canvas', [0, 0]]]) {
        it(`${label}, ${w}`, () => {
          const r = [...roster(TEMPLATES.agency), ...lone]
          const l = board(r, size)
          expect(strays(l, r)).toEqual([])
          expect(touching(l, r, lone.map((a) => a.name))).toEqual([])
          // Still under the tree, and the tiles still under everyone.
          const tree = Math.max(...roster(TEMPLATES.agency).filter((a) => !a.is_system).map((a) => l[a.name].r))
          for (const a of lone) expect(l[a.name].r, a.name).toBeGreaterThan(tree)
          const lowest = Math.max(...r.filter((a) => !a.is_system).map((a) => l[a.name].r))
          expect(l['widget:fleet-summary'].r).toBe(lowest + 1)
          expect(new Set(Object.values(l).map((p) => `${p.c},${p.r}`)).size).toBe(Object.keys(l).length)
        })
      }
    }
  })

  it('a loop in the reporting lines is cut, never followed', () => {
    const r = [{ name: 'a', tags: ['dept-x', 'reports-to-b'] }, { name: 'b', tags: ['dept-y', 'reports-to-a'] }]
    const l = orgChartLayout(r, [], orgMeta(r), [])
    expect(Object.keys(l).sort()).toEqual(['a', 'b'])
    expect(new Set(Object.values(l).map((p) => `${p.c},${p.r}`)).size).toBe(2)
  })

  it('agency: every department header is framed, clear of the canvas controls, open and closed', () => {
    // The validation of trinity#4857: headers clipped under the toolbar.
    const r = roster(TEMPLATES.agency)
    for (const size of [CLOSED, OPEN]) {
      const [w, h] = size
      const l = board(r, size)
      const { z, tx, ty } = firstLoadView(l, r, w, h)
      for (const zn of computeZones(l, r, orgMeta(r))) {
        const head = { x0: zn.x * z + tx, y0: zn.y * z + ty, x1: (zn.x + zn.w) * z + tx, y1: (zn.y + ZONE_CHROME.top) * z + ty }
        expect(head.y0, `${zn.dept} at ${w}`).toBeGreaterThanOrEqual(0)
        expect(head.x0, `${zn.dept} at ${w}`).toBeGreaterThanOrEqual(0)
        expect(head.x1, `${zn.dept} at ${w}`).toBeLessThanOrEqual(w)
        for (const o of firstViewObstacles(w, h)) {
          const clear = head.x1 <= o.x || head.x0 >= o.x + o.w || head.y1 <= o.y || head.y0 >= o.y + o.h
          expect(clear, `${zn.dept} header under a control at ${w}`).toBe(true)
        }
      }
    }
  })

  it('with no info tiles, the system agent alone sits below', () => {
    const r = roster(TEMPLATES.agency)
    const l = orgChartBoard(r, [], orgMeta(r), CORE, ...CLOSED)
    const lowest = Math.max(...r.filter((a) => !a.is_system).map((a) => l[a.name].r))
    expect(l['trinity-system']).toEqual({ c: 0, r: lowest + 1 })
  })

  it('without a canvas, the strict tree', () => {
    const r = roster(TEMPLATES.agency)
    expect(orgChartBoard(r, TILES, orgMeta(r), CORE)).toEqual(orgChartLayout(r, TILES, orgMeta(r), CORE))
  })
})
