// @vitest-environment jsdom
/**
 * #5126 — the real FleetGrid below and above 768 px.
 *
 * The Grid asks the window once whether it is a phone (`GRID_PHONE_QUERY`) and
 * that one answer does two things: it puts `gv-phone` and the phone positions
 * (CSS variables) on the canvas root, which the scoped CSS draws the zoom
 * buttons, the percentage, the legend and the top banners from; and it picks
 * the boxes the first view is fitted clear of. jsdom has no layout, so what is
 * pinned is that answer reaching both: the root's class and variables, and the
 * fit read back from the world transform.
 *
 * Mounted (#2918): FleetGrid with the real fleetGrid / firstRun stores, the
 * network mocked, `matchMedia` answering what the test says.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { nextTick } from 'vue'

const media = vi.hoisted(() => {
  const store = new Map()
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true,
    value: {
      getItem: (k) => (store.has(k) ? store.get(k) : null),
      setItem: (k, v) => store.set(k, String(v)),
      removeItem: (k) => store.delete(k),
      clear: () => store.clear(),
    },
  })
  // The window's answer to the phone question; every other query answers no.
  const state = { phone: false, asked: [], listeners: new Set() }
  const isPhoneQuery = (q) => /not all and \(min-width: 768px\)/.test(q)
  window.matchMedia = (q) => {
    state.asked.push(q)
    return {
      media: q,
      get matches() { return isPhoneQuery(q) ? state.phone : false },
      addEventListener(type, fn) { if (isPhoneQuery(q) && type === 'change') state.listeners.add(fn) },
      removeEventListener(type, fn) { state.listeners.delete(fn) },
      addListener() {},
      removeListener() {},
    }
  }
  return state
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
import { GRID_PHONE_QUERY, firstViewObstacles, firstLoadView, phoneCornerVars } from '@/utils/gridOrg'
import { cellXY, CELL_W, CELL_H } from '@/utils/gridLayout'

const SYSTEM = { name: 'trinity-system', status: 'running', is_system: true, tags: [] }
const CHIEF = { name: 'corbin', status: 'running', tags: ['dept-headquarters'] }
const BRAIN = { name: 'cornelius', status: 'running', tags: ['dept-headquarters', 'reports-to-corbin'] }

let canvas = { w: 1440, h: 800 }
Object.defineProperty(HTMLElement.prototype, 'clientWidth', { configurable: true, get() { return this.classList?.contains('fleet-canvas') ? canvas.w : 0 } })
Object.defineProperty(HTMLElement.prototype, 'clientHeight', { configurable: true, get() { return this.classList?.contains('fleet-canvas') ? canvas.h : 0 } })

let wrapper
beforeEach(() => {
  setActivePinia(createPinia())
  localStorage.clear()
  resizeCallbacks.length = 0
  media.phone = false
  media.asked.length = 0
  media.listeners.clear()
  canvas = { w: 1440, h: 800 }
  axiosMock.get.mockReset()
  axiosMock.put.mockReset()
  // A fresh install: the board is the automatic one, fitted clear of the controls.
  axiosMock.get.mockImplementation((url) => (String(url).includes('/onboarding/first-run')
    ? Promise.resolve({ data: { fresh_install: true, core_agents: ['corbin', 'cornelius'] }, headers: {} })
    : Promise.resolve({ data: {}, headers: {} })))
  axiosMock.put.mockImplementation(() => Promise.resolve({ data: { updated_at: 's1' } }))
})
afterEach(() => wrapper?.unmount())

async function mountGrid({ phone = false, w = 1440, h = 800 } = {}) {
  media.phone = phone
  canvas = { w, h }
  wrapper = mount(FleetGrid, {
    props: { agents: [SYSTEM, BRAIN, CHIEF], orgAgents: [SYSTEM, BRAIN, CHIEF], arrivals: [] },
    global: { stubs: { AgentTile: true, RouterLink: true, 'router-link': true } },
    attachTo: document.body,
  })
  await flushPromises()
  await nextTick()
  return wrapper
}

const root = () => wrapper.find('.fleet-canvas')
const phoneVar = (name) => root().element.style.getPropertyValue(name)

// The view FleetGrid ended on, read back from the world transform it drew.
function view() {
  const style = wrapper.find('.gv-world').attributes('style') || ''
  const t = style.match(/translate\((-?[\d.]+)px,\s*(-?[\d.]+)px\)/)
  const s = style.match(/scale\((-?[\d.]+)\)/)
  expect(t && s, `a world transform was drawn: "${style}"`).toBeTruthy()
  return { tx: Number(t[1]), ty: Number(t[2]), z: Number(s[1]) }
}
function cardsUnder(boxes) {
  const { tx, ty, z } = view()
  const under = []
  for (const [key, p] of Object.entries(useFleetGridStore().layout)) {
    const [x, y] = cellXY(p.c, p.r)
    const b = { l: (x - 28) * z + tx, t: y * z + ty, r: (x + CELL_W) * z + tx, b: (y + CELL_H) * z + ty }
    boxes.forEach((o, i) => {
      if (!(b.r <= o.x || b.l >= o.x + o.w || b.b <= o.y || b.t >= o.y + o.h)) under.push(`${key} under box ${i}`)
    })
  }
  return under
}

describe('#5126 — which arrangement the Grid draws', () => {
  it('asks the window the phone question, and nothing wider', async () => {
    await mountGrid()
    expect(media.asked).toContain(GRID_PHONE_QUERY)
  })

  it('from 768 px up: the arrangement it always had, and no phone positions on the root', async () => {
    await mountGrid({ phone: false })
    expect(root().classes()).not.toContain('gv-phone')
    for (const name of Object.keys(phoneCornerVars())) expect(phoneVar(name)).toBe('')
    // the controls themselves are all still there
    for (const q of ['.gv-zoomctl', '.gv-zoomlvl', '.gv-legend', '.gv-orgctl', '.gv-tilesctl']) {
      expect(wrapper.find(q).exists()).toBe(true)
    }
  })

  it('below 768 px: the phone arrangement, drawn at the numbers the fit math uses', async () => {
    await mountGrid({ phone: true, w: 390, h: 610 })
    expect(root().classes()).toContain('gv-phone')
    for (const [name, value] of Object.entries(phoneCornerVars())) expect(phoneVar(name)).toBe(value)
  })

  it('follows the window across the breakpoint both ways, and stops listening when it goes', async () => {
    await mountGrid({ phone: false })
    expect(media.listeners.size).toBe(1)
    const [onChange] = media.listeners

    media.phone = true
    onChange({ matches: true })
    await nextTick()
    expect(root().classes()).toContain('gv-phone')
    expect(phoneVar('--phone-legend-bottom')).toBe(phoneCornerVars()['--phone-legend-bottom'])

    media.phone = false
    onChange({ matches: false })
    await nextTick()
    expect(root().classes()).not.toContain('gv-phone')
    expect(phoneVar('--phone-legend-bottom')).toBe('')

    wrapper.unmount()
    wrapper = null
    expect(media.listeners.size).toBe(0)
  })
})

describe('#5126 — the first view is fitted clear of the controls where they are drawn', () => {
  it('on a phone: no card under the top-left zoom buttons, the percentage or the legend row', async () => {
    await mountGrid({ phone: true, w: 390, h: 610 })
    expect(useFleetGridStore().layoutIsAuto).toBe(true)
    expect(cardsUnder(firstViewObstacles(390, 610, { phone: true }))).toEqual([])
  })

  it('from 768 px up: still clear of the bottom-left zoom buttons and the bottom-right legend', async () => {
    await mountGrid({ phone: false, w: 1377, h: 789 })
    expect(cardsUnder(firstViewObstacles(1377, 789))).toEqual([])
  })

  it('turning a tablet to portrait re-fits the automatic board for the phone arrangement', async () => {
    const agents = [SYSTEM, BRAIN, CHIEF]
    await mountGrid({ phone: false, w: 1024, h: 600 })
    expect(cardsUnder(firstViewObstacles(1024, 600))).toEqual([])
    const before = view()

    canvas = { w: 600, h: 860 }
    media.phone = true
    const [onChange] = media.listeners
    onChange({ matches: true })
    await nextTick()
    await nextTick()
    await flushPromises()

    // The view is the one fitted for THIS canvas around the phone boxes, not
    // the one left over from the wide arrangement.
    const obstacles = firstViewObstacles(600, 860, { phone: true })
    const fitted = firstLoadView(useFleetGridStore().layout, agents, 600, 860, { obstacles })
    const after = view()
    expect(after).not.toEqual(before)
    expect(after.z).toBeCloseTo(fitted.z, 3)
    expect(after.tx).toBeCloseTo(fitted.tx, 1)
    expect(after.ty).toBeCloseTo(fitted.ty, 1)
    expect(cardsUnder(obstacles)).toEqual([])
  })
})
