// @vitest-environment jsdom
/**
 * trinity-enterprise#1419 item 3 — the first seconds of a fresh install's Grid.
 *
 * Seen on fresh sign-ups (2026-11-28): about ten seconds after setup the
 * Company Brain stood alone under a "No departments yet. Zones appear when
 * agents carry a department." banner that covered part of the summary tiles;
 * the Chief of Staff arrived above it and the view settled within about 40
 * seconds. No department banner on a fresh install's first view, and the first
 * paint does not show one of the pair alone for more than a moment.
 *
 * Mounted (#2918) on the ent#1416 harness (fleetGridFirstLoad1416): the real
 * FleetGrid with the real fleetGrid / firstRun stores, the network mocked.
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


const BARE_BRAIN = { ...BRAIN, tags: [] }     // the org tags land a poll after the agent
const BARE_CHIEF = { ...CHIEF, tags: [] }
const banner = (w) => w.find('.gv-emptyzones')
const arrivingNote = (w) => w.find('[data-testid="grid-pair-arriving"]')
const tile = (w, name) => w.find(`.gv-tile[data-agent="${name}"]`)

describe('the first seconds of a fresh Grid (ent#1419)', () => {
  afterEach(() => vi.useRealTimers())

  it('no department banner on a fresh install that has only the agents it came with', async () => {
    const w = await mountGrid([SYSTEM, BARE_BRAIN, BARE_CHIEF])
    expect(tile(w, 'corbin').exists()).toBe(true)
    expect(banner(w).exists()).toBe(false)
  })

  it('the banner still shows once the person has an agent of their own', async () => {
    const w = await mountGrid([SYSTEM, BARE_BRAIN, BARE_CHIEF, { name: 'lead-finder', status: 'running', tags: [] }])
    expect(banner(w).exists()).toBe(true)
  })

  it('an existing install keeps its banner', async () => {
    firstRunRead = () => Promise.resolve({ data: { fresh_install: false, core_agents: [] }, headers: {} })
    const w = await mountGrid([SYSTEM, { name: 'a1', status: 'running', tags: [] }], [])
    expect(banner(w).exists()).toBe(true)
  })

  it('the Brain is not shown alone while the Chief of Staff is on its way; both appear together', async () => {
    const w = await mountGrid([SYSTEM, BARE_BRAIN], ['cornelius'])
    expect(tile(w, 'cornelius').exists()).toBe(false)
    expect(arrivingNote(w).text()).toContain('Your Chief of Staff and Company Brain are arriving')
    const landed = [SYSTEM, BARE_BRAIN, BARE_CHIEF]
    await w.setProps({ agents: landed, orgAgents: landed })
    await flushPromises()
    expect(tile(w, 'cornelius').exists()).toBe(true)
    expect(tile(w, 'corbin').exists()).toBe(true)
    expect(arrivingNote(w).exists()).toBe(false)
  })

  it('a Chief of Staff that never comes does not hide the Brain for long', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const w = await mountGrid([SYSTEM, BARE_BRAIN], ['cornelius'])
    expect(tile(w, 'cornelius').exists()).toBe(false)
    vi.advanceTimersByTime(30000)
    await nextTick()
    expect(tile(w, 'cornelius').exists()).toBe(true)
    expect(arrivingNote(w).exists()).toBe(false)
  })

  it('the hold on a lone core agent happens at most once per browser (the 30 s running out counts)', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const first = await mountGrid([SYSTEM, BARE_BRAIN], ['cornelius'])
    expect(arrivingNote(first).exists()).toBe(true)
    vi.advanceTimersByTime(30000)
    await nextTick()
    expect(tile(first, 'cornelius').exists()).toBe(true)
    first.unmount()
    setActivePinia(createPinia())
    const again = await mountGrid([SYSTEM, BARE_BRAIN], ['cornelius'])
    expect(tile(again, 'cornelius').exists()).toBe(true)
    expect(arrivingNote(again).exists()).toBe(false)
  })

  it('a mount that never held anything does not use up the one hold', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    // Neither of the pair has landed yet when the 30 s run out: nothing was held.
    const early = await mountGrid([SYSTEM], [])
    vi.advanceTimersByTime(30000)
    await nextTick()
    early.unmount()
    setActivePinia(createPinia())
    const fresh = await mountGrid([SYSTEM, BARE_BRAIN], ['cornelius'])
    expect(arrivingNote(fresh).exists()).toBe(true)
  })

  it('a pair once seen together is never held back again in this browser (the Chief of Staff deleted later)', async () => {
    const first = await mountGrid([SYSTEM, BARE_BRAIN, BARE_CHIEF])
    expect(tile(first, 'corbin').exists()).toBe(true)
    first.unmount()
    setActivePinia(createPinia())
    const later = await mountGrid([SYSTEM, BARE_BRAIN], ['cornelius'])
    expect(tile(later, 'cornelius').exists()).toBe(true)
  })
})
