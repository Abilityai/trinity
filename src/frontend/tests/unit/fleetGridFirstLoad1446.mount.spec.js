// @vitest-environment jsdom
/**
 * The real FleetGrid on a fresh install after a system template is built
 * (trinity-enterprise#1446; since #1453 the org chart, read from the reporting
 * lines), framed on the person's agents: readable at 70% with the assistant
 * closed on a 1440x900 screen, 59.5% with it open (measured; a tree of nine on
 * the 384px lattice cannot reach 70% there); the info tiles and the system
 * agent a scroll below. "Arrange as org chart" (#1453) applies the same chart
 * on demand and saves it. Mounted (#2918) with the
 * real stores and the 1416 harness; the fit is read from the world transform.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { nextTick } from 'vue'

vi.hoisted(() => {
  const store = new Map()
  // jsdom on Node 20 (CI) exposes `window.localStorage` as a getter-only
  // accessor, so a plain assignment throws at load. Define it instead
  // (autonomyDialPanel.spec.js).
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true,
    value: {
      getItem: (k) => (store.has(k) ? store.get(k) : null),
      setItem: (k, v) => store.set(k, String(v)),
      removeItem: (k) => store.delete(k),
      clear: () => store.clear(),
    },
  })
  window.matchMedia = window.matchMedia || ((q) => ({
    matches: false, media: q, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {},
  }))
})
const { axiosMock, resizeCallbacks } = vi.hoisted(() => ({
  axiosMock: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn(), patch: vi.fn() },
  resizeCallbacks: [],
}))
vi.mock('axios', () => ({
  default: Object.assign(axiosMock, {
    create: () => ({ ...axiosMock, interceptors: { request: { use() {} }, response: { use() {} } }, defaults: { headers: { common: {} } } }),
    interceptors: { request: { use() {} }, response: { use() {} } },
    defaults: { headers: { common: {} } },
  }),
}))
vi.mock('@/stores/auth', () => ({
  useAuthStore: () => ({ authHeader: { Authorization: 'Bearer t' }, user: { role: 'admin' }, principalId: 'ada', isAuthenticated: true }),
}))

globalThis.ResizeObserver = class {
  constructor(cb) { resizeCallbacks.push(cb) }
  observe() {}
  unobserve() {}
  disconnect() {}
}

import FleetGrid from '@/components/FleetGrid.vue'
import { useFleetGridStore } from '@/stores/fleetGrid'
import { useFirstRunStore } from '@/stores/firstRun'
import { cellXY, defaultLayout, CELL_W, CELL_H } from '@/utils/gridLayout'

const SYSTEM = { name: 'trinity-system', status: 'running', is_system: true, tags: [] }
const CHIEF = { name: 'corbin', status: 'running', tags: ['dept-headquarters'] }
const BRAIN = { name: 'cornelius', status: 'running', tags: ['dept-headquarters', 'reports-to-corbin'] }

let canvas = { w: 1440, h: 800 }
// The first-run read FleetGrid makes for itself: a fresh install by default.
let firstRunRead
Object.defineProperty(HTMLElement.prototype, 'clientWidth', { configurable: true, get() { return this.classList?.contains('fleet-canvas') ? canvas.w : 0 } })
Object.defineProperty(HTMLElement.prototype, 'clientHeight', { configurable: true, get() { return this.classList?.contains('fleet-canvas') ? canvas.h : 0 } })

beforeEach(() => {
  setActivePinia(createPinia())
  localStorage.clear()
  resizeCallbacks.length = 0
  canvas = { w: 1440, h: 800 }
  axiosMock.get.mockReset()
  axiosMock.put.mockReset()
  firstRunRead = () => Promise.resolve({ data: { fresh_install: true, core_agents: ['corbin', 'cornelius'] }, headers: {} })
  axiosMock.get.mockImplementation((url) => (String(url).includes('/onboarding/first-run')
    ? firstRunRead()
    : Promise.resolve({ data: {}, headers: {} })))
  axiosMock.put.mockImplementation(() => Promise.resolve({ data: { updated_at: 's1' } }))
})

async function mountGrid(agents, core = ['corbin', 'cornelius']) {
  const fresh = firstRunRead
  firstRunRead = () => fresh().then((r) => ({ ...r, data: { ...r.data, core_agents: core } }))
  const wrapper = mount(FleetGrid, {
    props: { agents, orgAgents: agents, arrivals: [] },
    global: { stubs: { AgentTile: true, RouterLink: true, 'router-link': true } },
    attachTo: document.body,
  })
  await flushPromises()
  await nextTick()
  return wrapper
}

function worldTransform(wrapper) {
  const style = wrapper.find('.gv-world').attributes('style') || ''
  expect(style).toMatch(/scale|translate/)   // never a vacuous comparison of two blanks
  return style
}

const REQUESTS = ['front-door', 'research', 'data-sourcing']
const DESKS = ['sales', 'delivery', 'content', 'finance']
// The tags the instance's builder writes for the agency template (tandem-standard a68524a).
const AGENCY = [
  ...REQUESTS.map((k) => ({ name: `agency-${k}`, status: 'running', tags: ['dept-requests', k === 'front-door' ? 'reports-to-corbin' : 'reports-to-agency-front-door'] })),
  ...DESKS.map((k) => ({ name: `agency-${k}`, status: 'running', tags: ['dept-desks', 'reports-to-corbin'] })),
]
const ROSTER = [SYSTEM, BRAIN, CHIEF, ...AGENCY]
// The canvas overlays as measured in a real run (1416 mount spec).
const overlays = (w, h) => [
  { l: w - 285, t: 14, r: w - 16, b: 49 },
  { l: w - 74, t: 58, r: w - 16, b: 88 },
  { l: 14, t: h - 100, r: 44, b: h - 14 },
  { l: 50, t: h - 38, r: 80, b: h - 18 },
  { l: w - 404, t: h - 44, r: w - 84, b: h - 14 },
]
const readView = (wrapper) => {
  const m = worldTransform(wrapper).match(/translate\(([-\d.]+)px,\s*([-\d.]+)px\)\s*scale\(([-\d.]+)\)/)
  const [tx, ty, z] = m.slice(1).map(Number)
  return { tx, ty, z }
}

describe('FleetGrid first load after a built system (ent#1446, ent#1453)', () => {
  for (const [label, size, bar] of [['assistant closed', { w: 1377, h: 789 }, 0.7], ['assistant open', { w: 1041, h: 789 }, 0.595]]) {
    it(`1440x900 ${label}: the nine cards read at ${bar * 100}% or more, inside the canvas, none under a control`, async () => {
      canvas = size
      const wrapper = await mountGrid(ROSTER)
      const store = useFleetGridStore()
      const { tx, ty, z } = readView(wrapper)
      expect(store.layoutIsAuto).toBe(true)
      expect(z).toBeGreaterThanOrEqual(bar)
      const people = ROSTER.filter((a) => !a.is_system).map((a) => a.name)
      expect(people.length).toBe(9)
      for (const k of people) {
        const [x, y] = cellXY(store.layout[k].c, store.layout[k].r)
        const box = { l: (x - 28) * z + tx, t: y * z + ty, r: (x + CELL_W) * z + tx, b: (y + CELL_H) * z + ty }
        expect(box.l, `${k} left`).toBeGreaterThanOrEqual(0)
        expect(box.t, `${k} top`).toBeGreaterThanOrEqual(0)
        expect(box.r, `${k} right`).toBeLessThanOrEqual(size.w)
        expect(box.b, `${k} bottom`).toBeLessThanOrEqual(size.h)
        for (const o of overlays(size.w, size.h)) {
          expect(box.r <= o.l || box.l >= o.r || box.b <= o.t || box.t >= o.b, `${k} under ${JSON.stringify(o)}`).toBe(true)
        }
      }
      // The info tiles and the system agent: in a row below the agents, out of the first view.
      const lowest = Math.max(...people.map((n) => store.layout[n].r))
      const below = Object.entries(store.layout).filter(([k]) => !people.includes(k))
      expect(below.length).toBeGreaterThan(1)
      for (const [k, p] of below) {
        expect(p.r, k).toBe(lowest + 1)
        // Closed: a scroll away. Open, at 59.5%, the row's top shows under the
        // chart (80px of 789), never a card of the chart under it.
        expect(cellXY(p.c, p.r)[1] * z + ty, k).toBeGreaterThanOrEqual(size.h - (bar < 0.7 ? 80 : 0))
      }
      // The org chart: the Chief on top, the Brain straight under it, every line down.
      expect(store.layout.corbin.r).toBe(0)
      expect(store.layout.cornelius).toEqual({ c: store.layout.corbin.c, r: 1 })
      for (const a of AGENCY) {
        const m = a.tags.find((t) => t.startsWith('reports-to-')).slice('reports-to-'.length)
        expect(store.layout[a.name].r, a.name).toBeGreaterThan(store.layout[m].r)
      }
    })
  }

  it('a Grid somebody arranged is never re-arranged when the system arrives', async () => {
    canvas = { w: 1041, h: 789 }
    const hq = [SYSTEM, BRAIN, CHIEF]
    const wrapper = await mountGrid(hq)
    const store = useFleetGridStore()
    store.moveTile('corbin', 6, 3)
    await flushPromises()
    expect(store.layoutIsAuto).toBe(false)
    await wrapper.setProps({ agents: ROSTER, orgAgents: ROSTER })
    await flushPromises()
    await nextTick()
    expect(store.layout.corbin).toEqual({ c: 6, r: 3 })
    // No org chart over it: the Chief stays where the person put it, and the
    // newcomers are placed beside the saved layout, without collisions.
    const cells = AGENCY.map((a) => store.layout[a.name]).filter(Boolean)
    expect(cells.some((p, i) => cells.some((q, j) => i !== j && p.c === q.c && p.r === q.r))).toBe(false)
    expect(store.layout.cornelius).not.toEqual({ c: 6, r: 4 })
  })

  it('"Arrange as org chart" applies the chart over a saved layout and saves it as the person\'s', async () => {
    canvas = { w: 1377, h: 789 }
    const wrapper = await mountGrid(ROSTER)
    const store = useFleetGridStore()
    store.moveTile('agency-sales', 9, 9)
    await flushPromises()
    expect(store.layoutIsAuto).toBe(false)
    const setItem = vi.spyOn(localStorage, 'setItem')
    wrapper.vm.arrangeOrgChart()
    await flushPromises()
    await nextTick()
    expect(store.layoutIsAuto).toBe(false)
    expect(store.layout.corbin.r).toBe(0)
    expect(store.layout.cornelius).toEqual({ c: store.layout.corbin.c, r: 1 })
    expect(store.layout['agency-sales']).not.toEqual({ c: 9, r: 9 })
    for (const a of AGENCY) {
      const m = a.tags.find((t) => t.startsWith('reports-to-')).slice('reports-to-'.length)
      expect(store.layout[a.name].r, a.name).toBeGreaterThan(store.layout[m].r)
    }
    // Saved: the layout written for the person is the chart.
    const layouts = setItem.mock.calls.map(([, v]) => { try { return JSON.parse(v) } catch { return null } })
      .filter((v) => v && v.corbin && v['agency-sales'])
    expect(layouts.length).toBeGreaterThan(0)
    expect(layouts.at(-1)['agency-sales']).toEqual(store.layout['agency-sales'])
    expect(layouts.at(-1).corbin).toEqual({ c: store.layout.corbin.c, r: 0 })
    setItem.mockRestore()
    // Framed as on first load: readable at 70%.
    expect(readView(wrapper).z).toBeGreaterThanOrEqual(0.7)
  })
})
