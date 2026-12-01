/**
 * The Grid on first load after a system template is built (trinity-enterprise#1446).
 *
 * Driven with the tags the instance's builder writes for the `agency` template
 * of tandem-standard (a68524a), read back from a real build: `dept-requests`
 * (front-door, research, data-sourcing) and `dept-desks` (sales, delivery,
 * content, finance); research and data-sourcing report to the front door,
 * which hands them work; every agent nobody hands to reports to the Chief of
 * Staff. The bar (trinity-pm, on the dev path): headquarters plus the two
 * departments, nine cards, readable at FIRST_VIEW_MIN_ZOOM with the assistant
 * open on a 1440x900 screen, for a Grid nobody arranged.
 *
 * Measured: the boards of #1416 frame these nine at 45% (assistant closed) and
 * 34% (open). Nine cards, three info tiles and the system agent cannot all be
 * read at 70% on 1041x789 (three columns by four rows, less the corners under
 * the canvas controls), so the column board stands each department in one
 * column, its lead on top, puts the tiles and the system agent in a row below,
 * and frames the person's agents: 74% closed, 70% open.
 */
import { describe, it, expect } from 'vitest'
import {
  firstLoadLayout, firstLoadView, firstLoadBoard, firstLoadFit, FIRST_VIEW_MIN_ZOOM, computeZones, computeEdges, orgMeta,
  firstViewObstacles,
} from '@/utils/gridOrg'

const SYSTEM = { name: 'trinity-system', is_system: true, tags: [] }
const CHIEF = { name: 'corbin', tags: ['dept-headquarters'] }
const BRAIN = { name: 'cornelius', tags: ['dept-headquarters', 'reports-to-corbin'] }
const CORE = ['corbin', 'cornelius']
const TILES = ['widget:fleet-summary', 'widget:capacity', 'widget:subscriptions']
const REQUESTS = ['front-door', 'research', 'data-sourcing']
const DESKS = ['sales', 'delivery', 'content', 'finance']
const AGENCY = [
  ...REQUESTS.map((k) => ({ name: `agency-${k}`, tags: ['dept-requests', k === 'front-door' ? 'reports-to-corbin' : 'reports-to-agency-front-door'] })),
  ...DESKS.map((k) => ({ name: `agency-${k}`, tags: ['dept-desks', 'reports-to-corbin'] })),
]
const ROSTER = [SYSTEM, BRAIN, CHIEF, ...AGENCY]
const PEOPLE = ROSTER.filter((a) => !a.is_system).map((a) => a.name)
const builder = (agents = ROSTER, tiles = TILES) =>
  (tileCols, shape = {}) => firstLoadLayout(agents, tiles, orgMeta(agents), CORE, { tileCols, ...shape })
const OPEN = [1041, 789]
const CLOSED = [1377, 789]
// The bar with the assistant open is what the board with its department
// headers framed measures at 1440x900: 68.5%, set on the PR (trinity#4857).
// Closed stays at FIRST_VIEW_MIN_ZOOM (70%).
const OPEN_BAR = 0.685
const bar = (w) => (w === OPEN[0] ? OPEN_BAR : FIRST_VIEW_MIN_ZOOM)

describe('the first-load board after a built system (ent#1446)', () => {
  it('reads at 70% or more closed and 68.5% or more open on a 1440x900 screen', () => {
    for (const [w, h] of [OPEN, CLOSED]) {
      const board = firstLoadBoard(builder(), w, h, {}, ROSTER)
      expect(firstLoadView(board, ROSTER, w, h).z, `${w}x${h}`).toBeGreaterThanOrEqual(bar(w))
    }
    expect(FIRST_VIEW_MIN_ZOOM).toBe(0.7)
  })

  it('is the column board: headquarters, then each department in one column, its lead on top', () => {
    const l = firstLoadBoard(builder(), ...OPEN, {}, ROSTER)
    expect(l.corbin).toEqual({ c: 0, r: 0 })
    expect(l.cornelius).toEqual({ c: 0, r: 1 })
    expect(DESKS.map((k) => l[`agency-${k}`].c)).toEqual([1, 1, 1, 1])                     // the larger department first
    expect(['content', 'delivery', 'finance', 'sales'].map((k) => l[`agency-${k}`].r)).toEqual([0, 1, 2, 3])
    // The lead on top, one row down: it reports to the Chief of Staff, so it
    // sits level with the Brain and its line runs down (28682ded7).
    expect(l['agency-front-door']).toEqual({ c: 2, r: 1 })
    expect([l['agency-data-sourcing'], l['agency-research']]).toEqual([{ c: 2, r: 2 }, { c: 2, r: 3 }])
  })

  it('puts the info tiles and the system agent in a row below, out of the first view', () => {
    const l = firstLoadBoard(builder(), ...OPEN, {}, ROSTER)
    const lowest = Math.max(...PEOPLE.map((n) => l[n].r))
    for (const k of [...TILES, 'trinity-system']) expect(l[k].r, k).toBe(lowest + 1)
    const y = (lowest + 1) * (216 + 50)
    const closed = firstLoadView(firstLoadBoard(builder(), ...CLOSED, {}, ROSTER), ROSTER, ...CLOSED)
    expect(y * closed.z + closed.ty).toBeGreaterThan(CLOSED[1])                           // closed: a scroll away
    // Open, at the 68.5% bar the tile row's top edge shows: 23px of 789 (the
    // cost of framing the department headers, named on trinity#4857). Pinned
    // so a wider peek fails.
    const { z, ty } = firstLoadView(l, ROSTER, ...OPEN)
    expect(OPEN[1] - (y * z + ty)).toBeLessThanOrEqual(23)
    // The whole board, tiles and all, could only be framed far under the bar.
    expect(firstLoadFit(l, ...OPEN).z).toBeLessThan(FIRST_VIEW_MIN_ZOOM)
  })

  it('frames three zones apart, one per department, and every line inside a department runs down', () => {
    const l = firstLoadBoard(builder(), ...OPEN, {}, ROSTER)
    const zones = computeZones(l, ROSTER, orgMeta(ROSTER))
    expect(zones.map((z) => [z.dept, z.count]).sort()).toEqual([['desks', 4], ['headquarters', 2], ['requests', 3]])
    const edges = computeEdges(l, ROSTER)
    expect(edges.length).toBe(1 + AGENCY.length)          // the Brain's line, and one per agent of the system
    for (const k of ['research', 'data-sourcing']) expect(l[`agency-${k}`].r).toBeGreaterThan(l['agency-front-door'].r)
  })

  it('keeps the boards of #1416 for a roster with no department of its own', () => {
    const plain = [SYSTEM, BRAIN, CHIEF, { name: 'helper', tags: [] }]
    for (const [w, h] of [OPEN, CLOSED, [881, 689]]) {
      const got = firstLoadBoard(builder(plain), w, h, {}, plain)
      const before = firstLoadBoard((c) => firstLoadLayout(plain, TILES, orgMeta(plain), CORE, { tileCols: c }), w, h)
      expect(got).toEqual(before)
      expect(Object.entries(got).filter(([k]) => k.startsWith('widget:')).every(([, p]) => p.r < 0)).toBe(true)
    }
  })

  it('keeps a board that already reads: the column board is only for one that does not', () => {
    const small = [SYSTEM, BRAIN, CHIEF, { name: 'agency-front-door', tags: ['dept-requests', 'reports-to-corbin'] }]
    const l = firstLoadBoard(builder(small), ...CLOSED, {}, small)
    expect(l['widget:fleet-summary'].r).toBe(-1)
    expect(firstLoadView(l, small, ...CLOSED)).toEqual(firstLoadFit(l, ...CLOSED))
  })

  it('frames the whole board unless every tile and the system agent sit below the agents', () => {
    const regular = builder()(null)
    expect(firstLoadView(regular, ROSTER, ...OPEN)).toEqual(firstLoadFit(regular, ...OPEN))
    const columns = builder()(null, { columns: true })
    expect(firstLoadView(columns, null, ...OPEN)).toEqual(firstLoadFit(columns, ...OPEN))   // no roster: the whole board
  })

  it('with no info tiles, the system agent alone sits below', () => {
    const l = firstLoadBoard(builder(ROSTER, []), ...OPEN, {}, ROSTER)
    expect(l['trinity-system']).toEqual({ c: 0, r: 4 })
    expect(firstLoadView(l, ROSTER, ...OPEN).z).toBeGreaterThanOrEqual(OPEN_BAR)
  })

  it('frames the departments with their headers: no header above the canvas or under a control, open and closed', () => {
    // The validation of PR #4857 (assistant closed): HEADQUARTERS, DESKS and
    // REQUESTS were clipped under the toolbar, the view framed on the cards alone.
    for (const [w, h] of [OPEN, CLOSED]) {
      const board = firstLoadBoard(builder(), w, h, {}, ROSTER)
      const { z, tx, ty } = firstLoadView(board, ROSTER, w, h)
      expect(z, `${w}x${h}`).toBeGreaterThanOrEqual(bar(w))
      const zones = computeZones(board, ROSTER, orgMeta(ROSTER))
      expect(zones.map((zn) => zn.dept).sort()).toEqual(['desks', 'headquarters', 'requests'])
      for (const zn of zones) {
        // The header band: the zone's top ZONE_CHROME.top (34px) across its width.
        const head = { x0: zn.x * z + tx, y0: zn.y * z + ty, x1: (zn.x + zn.w) * z + tx, y1: (zn.y + 34) * z + ty }
        expect(head.y0, `${zn.dept} header top at ${w}x${h}`).toBeGreaterThanOrEqual(0)
        expect(head.x0, `${zn.dept} header left at ${w}x${h}`).toBeGreaterThanOrEqual(0)
        expect(head.x1, `${zn.dept} header right at ${w}x${h}`).toBeLessThanOrEqual(w)
        for (const o of firstViewObstacles(w, h)) {
          const clear = head.x1 <= o.x || head.x0 >= o.x + o.w || head.y1 <= o.y || head.y0 >= o.y + o.h
          expect(clear, `${zn.dept} header under a control at ${w}x${h}`).toBe(true)
        }
      }
    }
  })
})
