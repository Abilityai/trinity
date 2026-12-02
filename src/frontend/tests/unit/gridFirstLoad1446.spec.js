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
 * Since trinity-enterprise#1453 a built system opens as its org chart
 * (`orgChartBoard`, gridOrgChart1453.spec.js); the column board this file
 * pinned is gone. What stays here: the boards of #1416 for a roster with no
 * department of its own, and `firstLoadView` framing the people when every
 * info tile and the system agent sit below them.
 */
import { describe, it, expect } from 'vitest'
import {
  firstLoadLayout, firstLoadView, firstLoadBoard, firstLoadFit, orgMeta, orgChartLayout,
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
const builder = (agents = ROSTER, tiles = TILES) =>
  (tileCols) => firstLoadLayout(agents, tiles, orgMeta(agents), CORE, { tileCols })
const OPEN = [1041, 789]
const CLOSED = [1377, 789]

describe('the first-load board after a built system (ent#1446)', () => {
  it('keeps the boards of #1416 for a roster with no department of its own', () => {
    const plain = [SYSTEM, BRAIN, CHIEF, { name: 'helper', tags: [] }]
    for (const [w, h] of [OPEN, CLOSED, [881, 689]]) {
      const got = firstLoadBoard(builder(plain), w, h, {}, plain)
      const before = firstLoadBoard((c) => firstLoadLayout(plain, TILES, orgMeta(plain), CORE, { tileCols: c }), w, h)
      expect(got).toEqual(before)
      expect(Object.entries(got).filter(([k]) => k.startsWith('widget:')).every(([, p]) => p.r < 0)).toBe(true)
    }
  })

  it('keeps a board that already reads', () => {
    const small = [SYSTEM, BRAIN, CHIEF, { name: 'agency-front-door', tags: ['dept-requests', 'reports-to-corbin'] }]
    const l = firstLoadBoard(builder(small), ...CLOSED, {}, small)
    expect(l['widget:fleet-summary'].r).toBe(-1)
    expect(firstLoadView(l, small, ...CLOSED)).toEqual(firstLoadFit(l, ...CLOSED))
  })

  it('frames the whole board unless every tile and the system agent sit below the agents', () => {
    const regular = builder()(null)
    expect(firstLoadView(regular, ROSTER, ...OPEN)).toEqual(firstLoadFit(regular, ...OPEN))
    const chart = orgChartLayout(ROSTER, TILES, orgMeta(ROSTER), CORE)
    expect(firstLoadView(chart, null, ...OPEN)).toEqual(firstLoadFit(chart, ...OPEN))   // no roster: the whole board
    expect(firstLoadView(chart, ROSTER, ...OPEN)).not.toEqual(firstLoadFit(chart, ...OPEN))   // the people framed
  })

})
