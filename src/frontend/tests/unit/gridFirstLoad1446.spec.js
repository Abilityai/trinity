/**
 * The Grid on first load after a system template is built (trinity-enterprise#1446):
 * the template's department sits beside the headquarters pair, its lead alone
 * on the block's top row and the rest below, so every reporting line runs down
 * (the lead to the Chief of Staff, each other agent to the lead), and the board
 * stays readable with the assistant open and closed.
 *
 * Driven with the tags the instance's builder writes (`dept-<department>` on
 * every agent of the system, `reports-to-corbin` on the lead and
 * `reports-to-<lead>` on the rest), read back through the overlay's own
 * `computeZones` / `computeEdges`.
 */
import { describe, it, expect } from 'vitest'
import { firstLoadLayout, firstLoadFit, firstLoadBoard, FIRST_VIEW_MIN_ZOOM, computeZones, computeEdges, orgMeta } from '@/utils/gridOrg'

const SYSTEM = { name: 'trinity-system', is_system: true, tags: [] }
const CHIEF = { name: 'corbin', tags: ['dept-headquarters'] }
const BRAIN = { name: 'cornelius', tags: ['dept-headquarters', 'reports-to-corbin'] }
const CORE = ['corbin', 'cornelius']
const TILES = ['widget:fleet-summary', 'widget:capacity', 'widget:subscriptions']
const KEYS = ['content', 'data-sourcing', 'delivery', 'finance', 'front-door', 'research', 'sales']
const AGENCY = KEYS.map((k) => ({
  name: `agency-${k}`,
  tags: ['dept-agency', k === 'front-door' ? 'reports-to-corbin' : 'reports-to-agency-front-door'],
}))
const ROSTER = [SYSTEM, BRAIN, CHIEF, ...AGENCY]
const build = (agents = ROSTER) => (tileCols) => firstLoadLayout(agents, TILES, orgMeta(agents), CORE, { tileCols })

describe('firstLoadLayout with a built system template (ent#1446)', () => {
  it('puts the lead alone on the top row of its department, the rest below it', () => {
    const l = build()(null)
    const lead = l['agency-front-door']
    expect(lead.r).toBe(1)                                                 // level with the Brain, below the Chief of Staff
    expect(lead.c).toBeGreaterThan(Math.max(l.corbin.c, l.cornelius.c))   // beside the pair, never on it
    for (const a of AGENCY) {
      if (a.name === 'agency-front-door') continue
      expect(l[a.name].r).toBeGreaterThan(lead.r)
      expect(l[a.name].c).toBeGreaterThanOrEqual(lead.c)
    }
    expect(l.corbin).toEqual({ c: 0, r: 0 })
    expect(l.cornelius).toEqual({ c: 0, r: 1 })
  })

  it('draws every line downward, manager above report', () => {
    const l = build()(null)
    const edges = computeEdges(l, ROSTER)
    expect(edges.length).toBe(1 + AGENCY.length)    // the Brain's line, the lead's and six to the lead
    for (const a of ROSTER) {
      for (const t of a.tags) {
        if (!t.startsWith('reports-to-')) continue
        expect(l[t.slice('reports-to-'.length)].r).toBeLessThan(l[a.name].r)
      }
    }
  })

  it('frames the department as one zone holding all seven, apart from headquarters', () => {
    const zones = computeZones(build()(null), ROSTER, orgMeta(ROSTER))
    expect(zones.map((z) => [z.dept, z.count])).toEqual([['agency', 7], ['headquarters', 2]])
  })

  // Measured, not assumed: ten agents, the info tiles and the system agent
  // frame at 0.53 (assistant closed, 1377x789) and 0.395 (open, 1041x789),
  // under FIRST_VIEW_MIN_ZOOM; the board is as wide as the same seven agents
  // get today with no lead, so the org-chart shape costs no zoom.
  it('frames as large as the same department without a lead, open and closed', () => {
    const flat = [SYSTEM, BRAIN, CHIEF, ...KEYS.map((k) => ({ name: `agency-${k}`, tags: ['dept-agency'] }))]
    for (const [w, h] of [[1377, 789], [1041, 789], [1217, 689], [881, 689]]) {
      const z = firstLoadFit(firstLoadBoard(build(), w, h), w, h).z
      expect(z).toBeGreaterThanOrEqual(firstLoadFit(firstLoadBoard(build(flat), w, h), w, h).z)
    }
    expect(FIRST_VIEW_MIN_ZOOM).toBe(0.7)
  })

  it('leaves a department with no lead as it was: a plain block in name order', () => {
    const flat = KEYS.map((k) => ({ name: `agency-${k}`, tags: ['dept-agency'] }))
    const l = build([SYSTEM, BRAIN, CHIEF, ...flat])(null)
    expect(l['agency-content']).toEqual({ c: 1, r: 0 })
    expect(l['agency-data-sourcing']).toEqual({ c: 2, r: 0 })
    expect(l['agency-front-door']).toEqual({ c: 2, r: 1 })
  })
})
