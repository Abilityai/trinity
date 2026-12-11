// @vitest-environment jsdom
/**
 * A saved Grid board opens centred (both axes) on the layout it actually
 * shows. The mount-time fit can run before the server's layout record
 * replaces the first-paint layout; the board then re-fits on the record, on a
 * resize and on a roster change, until the person pans or zooms, and never
 * after.
 *
 * Mounted like fleetGridFirstLoad1416.mount.spec.js: the real fleetGrid /
 * firstRun / prefs stores, the network mocked. jsdom has no layout, so the
 * canvas size comes through clientWidth/clientHeight and the fit is read back
 * from the world transform.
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
import { contentBBox, fitTransform } from '@/utils/gridLayout'

const A = { name: 'alpha', status: 'running', tags: [] }
const B = { name: 'beta', status: 'running', tags: [] }
const C = { name: 'gamma', status: 'running', tags: [] }

// The browser's cached copy (first paint) and the server's record (lands later).
const CACHED = { alpha: { c: 20, r: 20 }, beta: { c: 21, r: 20 }, gamma: { c: 22, r: 20 } }
const SERVER = { alpha: { c: 0, r: 0 }, beta: { c: 0, r: 1 }, gamma: { c: 0, r: 3 } }

let canvas = { w: 1440, h: 800 }
let releasePrefs
Object.defineProperty(HTMLElement.prototype, 'clientWidth', { configurable: true, get() { return this.classList?.contains('fleet-canvas') ? canvas.w : 0 } })
Object.defineProperty(HTMLElement.prototype, 'clientHeight', { configurable: true, get() { return this.classList?.contains('fleet-canvas') ? canvas.h : 0 } })

beforeEach(() => {
  setActivePinia(createPinia())
  localStorage.clear()
  localStorage.setItem('trinity-grid-layout-v2:ada', JSON.stringify(CACHED))
  resizeCallbacks.length = 0
  canvas = { w: 1440, h: 800 }
  axiosMock.get.mockReset()
  axiosMock.put.mockReset()
  const prefs = new Promise((resolve) => { releasePrefs = resolve })
  axiosMock.get.mockImplementation((url) => {
    const u = String(url)
    if (u.includes('/onboarding/first-run')) return Promise.resolve({ data: { fresh_install: false, core_agents: [] }, headers: {} })
    if (u.includes('/users/me/preferences')) return prefs
    return Promise.resolve({ data: {}, headers: {} })
  })
  axiosMock.put.mockImplementation(() => Promise.resolve({ data: { updated_at: 's1' } }))
})

afterEach(() => {
  document.body.innerHTML = ''
})

async function mountGrid(agents) {
  const wrapper = mount(FleetGrid, {
    props: { agents, orgAgents: agents, arrivals: [] },
    global: { stubs: { AgentTile: true, RouterLink: true, 'router-link': true } },
    attachTo: document.body,
  })
  await flushPromises()
  await nextTick()
  return wrapper
}

async function landServerRecord() {
  releasePrefs({ data: { preferences: { grid_layout: { value: SERVER, updated_at: 's0' } } }, headers: {} })
  await flushPromises()
  await nextTick()
  await nextTick()
}

function view(wrapper) {
  const style = wrapper.find('.gv-world').attributes('style') || ''
  const m = style.match(/translate\(([-\d.]+)px,\s*([-\d.]+)px\)\s*scale\(([-\d.]+)\)/)
  expect(m, style).toBeTruthy()   // never a vacuous comparison of two blanks
  return { tx: +m[1], ty: +m[2], z: +m[3] }
}

function expectCentredOn(wrapper, layout) {
  const want = fitTransform(contentBBox(layout), canvas.w, canvas.h)
  const got = view(wrapper)
  expect(got.z).toBeCloseTo(want.z, 4)
  expect(got.tx).toBeCloseTo(want.tx, 2)
  expect(got.ty).toBeCloseTo(want.ty, 2)
}

describe('a saved Grid board opens centred on what it shows', () => {
  it('re-fits when the server record replaces the first-paint layout', async () => {
    const wrapper = await mountGrid([A, B, C])
    const store = useFleetGridStore()
    expect(store.layout.alpha).toEqual({ c: 20, r: 20 })
    await landServerRecord()
    expect(store.layout.alpha).toEqual({ c: 0, r: 0 })
    expectCentredOn(wrapper, store.layout)
  })

  it('stays centred on a resize while the view is untouched', async () => {
    const wrapper = await mountGrid([A, B, C])
    await landServerRecord()
    canvas = { w: 900, h: 1000 }
    resizeCallbacks.forEach((cb) => cb([]))
    await nextTick()
    await nextTick()
    expectCentredOn(wrapper, useFleetGridStore().layout)
  })

  it('never moves the view after the person zooms, even when the record or the roster changes', async () => {
    const wrapper = await mountGrid([A, B, C])
    wrapper.find('.fleet-canvas').element.dispatchEvent(new WheelEvent('wheel', { deltaY: -120, clientX: 100, clientY: 100, bubbles: true, cancelable: true }))
    await nextTick()
    const before = view(wrapper)
    await landServerRecord()
    await wrapper.setProps({ agents: [A, B], orgAgents: [A, B] })
    await flushPromises()
    await nextTick()
    expect(view(wrapper)).toEqual(before)
  })
})
