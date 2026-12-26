// @vitest-environment jsdom
/**
 * #5325 — departments on the Dashboard's Grid view, driven through the real
 * FleetGrid with the real stores and the network mocked (the harness of
 * fleetGridFirstLoad1446.mount.spec.js):
 *
 *   1. "Adding agents to <dept>" counts the different agents added, and a
 *      click on an agent already in that department saves nothing.
 *   2. An agent is removed from its department on the Grid — the zone
 *      header's "Remove agents", then a click on the tile — with Undo; an
 *      ordinary drag never removes one.
 *   3. "Group by dept" arranges the departments around the info tiles: no
 *      agent shares a cell with an info tile, and the info tiles stay put.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { nextTick } from 'vue'

vi.hoisted(() => {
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
  window.matchMedia = window.matchMedia || ((q) => ({
    matches: false, media: q, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {},
  }))
})
const { axiosMock } = vi.hoisted(() => ({
  axiosMock: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn(), patch: vi.fn() },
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

globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} }
// jsdom has no pointer capture; the tile drag only needs the call to exist.
HTMLElement.prototype.setPointerCapture = HTMLElement.prototype.setPointerCapture || function () {}

import FleetGrid from '@/components/FleetGrid.vue'
import { useFleetGridStore } from '@/stores/fleetGrid'
import { useNetworkStore } from '@/stores/network'

Object.defineProperty(HTMLElement.prototype, 'clientWidth', { configurable: true, get() { return this.classList?.contains('fleet-canvas') ? 1440 : 0 } })
Object.defineProperty(HTMLElement.prototype, 'clientHeight', { configurable: true, get() { return this.classList?.contains('fleet-canvas') ? 800 : 0 } })

/** Every PUT of an agent's tags, in order: { agent, tags }. */
let tagWrites
/** Make the next tag write for `agent` fail with this HTTP status. */
let failNextFor
/** When set, tag writes wait until `release()` is called. */
let held

beforeEach(() => {
  setActivePinia(createPinia())
  localStorage.clear()
  tagWrites = []
  failNextFor = {}
  held = null
  axiosMock.get.mockReset()
  axiosMock.put.mockReset()
  axiosMock.get.mockImplementation((url) => {
    if (String(url).includes('/onboarding/first-run')) {
      return Promise.resolve({ data: { fresh_install: false, core_agents: [] }, headers: {} })
    }
    // After a refused write the store re-reads the agent's tags: the server
    // still holds what it held.
    const m = String(url).match(/^\/api\/agents\/([^/]+)\/tags$/)
    if (m) return Promise.resolve({ data: { tags: [...tagsOf(decodeURIComponent(m[1]))] } })
    return Promise.resolve({ data: {}, headers: {} })
  })
  axiosMock.put.mockImplementation((url, body) => {
    const m = String(url).match(/^\/api\/agents\/([^/]+)\/tags$/)
    if (!m) return Promise.resolve({ data: { updated_at: 's1' } })
    const agent = decodeURIComponent(m[1])
    if (failNextFor[agent]) {
      const status = failNextFor[agent]
      delete failNextFor[agent]
      return Promise.reject(Object.assign(new Error('refused'), { response: { status } }))
    }
    tagWrites.push({ agent, tags: [...body.tags] })
    const res = { data: { tags: [...body.tags] } }
    return held ? held.then(() => res) : Promise.resolve(res)
  })
})

const mounted = []
afterEach(() => {
  while (mounted.length) mounted.pop().unmount()
})

/** The roster lives in the network store, as on the Dashboard, so a tag write
 *  lands on the same objects the Grid reads. */
async function mountGrid(roster) {
  const net = useNetworkStore()
  net.agents = roster.map((a) => ({ status: 'running', ...a, tags: [...(a.tags || [])] }))
  const wrapper = mount(FleetGrid, {
    props: { agents: net.agents, orgAgents: net.agents, arrivals: [] },
    global: { stubs: { AgentTile: true, RouterLink: true, 'router-link': true } },
    attachTo: document.body,
  })
  mounted.push(wrapper)
  await flushPromises()
  await nextTick()
  return wrapper
}

const tile = (wrapper, name) => wrapper.find(`.gv-tile[data-agent="${name}"]`)
const tagsOf = (name) => useNetworkStore().agents.find((a) => a.name === name).tags
const buttonByText = (wrapper, text) => wrapper.findAll('button').find((b) => b.text() === text)

/** A plain click on a tile: pointer down and up on the same spot. */
/** jsdom has no PointerEvent: a MouseEvent carrying a pointerId stands in. */
function pointer(t, type, x, y) {
  const e = new MouseEvent(type, { bubbles: true, cancelable: true, button: 0, clientX: x, clientY: y })
  Object.defineProperty(e, 'pointerId', { value: 1 })
  t.element.dispatchEvent(e)
}

async function clickTile(wrapper, name) {
  const t = tile(wrapper, name)
  pointer(t, 'pointerdown', 200, 200)
  pointer(t, 'pointerup', 200, 200)
  await flushPromises()
}

/** A drag of a tile by (dx, dy) screen pixels. */
async function dragTile(wrapper, name, dx, dy) {
  const t = tile(wrapper, name)
  pointer(t, 'pointerdown', 200, 200)
  pointer(t, 'pointermove', 200 + dx, 200 + dy)
  pointer(t, 'pointerup', 200 + dx, 200 + dy)
  await flushPromises()
}

async function startNewDept(wrapper, name) {
  await buttonByText(wrapper, 'New dept').trigger('click')
  await wrapper.find('#gv-newdept-name').setValue(name)
  await buttonByText(wrapper, 'Create').trigger('click')
  await flushPromises()
}

const zoneHead = (wrapper, dept) =>
  wrapper.findAll('.gv-zone').find((z) => z.find('.zname').text() === dept)

describe('#5325 — the "Adding agents" count is agents, not clicks', () => {
  const ROSTER = [{ name: 'alpha' }, { name: 'beta' }, { name: 'gamma' }]

  it('five clicks on one tile add one agent, save once, and the closing toast says 1', async () => {
    const wrapper = await mountGrid(ROSTER)
    await startNewDept(wrapper, 'logistics')
    for (let i = 0; i < 5; i++) await clickTile(wrapper, 'alpha')

    expect(tagWrites).toEqual([{ agent: 'alpha', tags: ['dept-logistics'] }])
    expect(wrapper.find('.gv-assignbanner').text()).toContain('1 so far')

    await clickTile(wrapper, 'beta')
    await clickTile(wrapper, 'beta')
    expect(tagWrites.map((w) => w.agent)).toEqual(['alpha', 'beta'])
    expect(wrapper.find('.gv-assignbanner').text()).toContain('2 so far')

    await buttonByText(wrapper, 'Done').trigger('click')
    expect(wrapper.find('.gv-orgtoast').text()).toContain('logistics: 2 agents assigned')
  })

  it('an agent already in the department changes nothing and saves nothing', async () => {
    const wrapper = await mountGrid([{ name: 'alpha', tags: ['dept-logistics'] }, { name: 'beta' }])
    await startNewDept(wrapper, 'logistics')
    await clickTile(wrapper, 'alpha')
    expect(tagWrites).toEqual([])
    expect(wrapper.find('.gv-assignbanner').text()).toContain('0 so far')
    await buttonByText(wrapper, 'Done').trigger('click')
    expect(wrapper.find('.gv-orgtoast').exists()).toBe(false)
  })

  it('two quick clicks before the first save returns still save once', async () => {
    const wrapper = await mountGrid(ROSTER)
    await startNewDept(wrapper, 'logistics')
    let release
    held = new Promise((r) => { release = r })
    await clickTile(wrapper, 'alpha')
    await clickTile(wrapper, 'alpha')
    held = null
    release()
    await flushPromises()
    expect(tagWrites.map((w) => w.agent)).toEqual(['alpha'])
    expect(wrapper.find('.gv-assignbanner').text()).toContain('1 so far')
  })

  it('a click on an info tile adds nothing and saves nothing', async () => {
    const wrapper = await mountGrid(ROSTER)
    await startNewDept(wrapper, 'logistics')
    await clickTile(wrapper, 'widget:fleet-summary')
    expect(tagWrites).toEqual([])
    expect(wrapper.find('.gv-orgtoast').exists()).toBe(false)
  })

  it('a failed save is not counted', async () => {
    const wrapper = await mountGrid(ROSTER)
    await startNewDept(wrapper, 'logistics')
    failNextFor.alpha = 403
    await clickTile(wrapper, 'alpha')
    expect(wrapper.find('.gv-assignbanner').text()).toContain('0 so far')
  })
})

describe('#5325 — removing an agent from its department on the Grid', () => {
  const ROSTER = [
    { name: 'alpha', tags: ['dept-ops', 'research'] },
    { name: 'beta', tags: ['dept-ops', 'reports-to-alpha'] },
    { name: 'gamma', tags: ['dept-sales'] },
  ]

  it('every department zone carries a "Remove agents" control', async () => {
    const wrapper = await mountGrid(ROSTER)
    for (const dept of ['ops', 'sales']) {
      const btn = zoneHead(wrapper, dept).find('[data-testid="zone-remove"]')
      expect(btn.exists(), dept).toBe(true)
      expect(btn.text()).toBe('Remove agents')
    }
  })

  it('removes the clicked member, keeps its other tags, and Undo puts it back', async () => {
    const wrapper = await mountGrid(ROSTER)
    await zoneHead(wrapper, 'ops').find('[data-testid="zone-remove"]').trigger('click')
    expect(wrapper.find('.gv-assignbanner').text()).toContain('Removing agents from')
    expect(wrapper.find('.gv-assignbanner').text()).toContain('ops')

    await clickTile(wrapper, 'beta')
    expect(tagWrites).toEqual([{ agent: 'beta', tags: ['reports-to-alpha'] }])
    expect(zoneHead(wrapper, 'ops').find('.zstat').text()).toContain('1 agent')
    const toast = wrapper.find('.gv-orgtoast')
    expect(toast.text()).toContain('beta removed from ops')

    await toast.find('button.undo').trigger('click')
    await flushPromises()
    expect(tagWrites[1]).toEqual({ agent: 'beta', tags: ['dept-ops', 'reports-to-alpha'] })
    expect(zoneHead(wrapper, 'ops').find('.zstat').text()).toContain('2 agents')
  })

  it('Enter on a focused member tile removes it, as a click does', async () => {
    const wrapper = await mountGrid(ROSTER)
    await zoneHead(wrapper, 'ops').find('[data-testid="zone-remove"]').trigger('click')
    await tile(wrapper, 'beta').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(tagWrites).toEqual([{ agent: 'beta', tags: ['reports-to-alpha'] }])
  })

  it('while removing, the tiles a click would not touch are marked, and members are not', async () => {
    const wrapper = await mountGrid(ROSTER)
    await zoneHead(wrapper, 'ops').find('[data-testid="zone-remove"]').trigger('click')
    expect(tile(wrapper, 'alpha').classes()).toContain('removable')
    expect(tile(wrapper, 'alpha').classes()).not.toContain('outside')
    expect(tile(wrapper, 'gamma').classes()).toContain('outside')
    expect(tile(wrapper, 'widget:fleet-summary').classes()).toContain('outside')
    await buttonByText(wrapper, 'Done').trigger('click')
    expect(wrapper.findAll('.gv-tile.outside').length).toBe(0)
  })

  it('a click on an agent outside the department saves nothing', async () => {
    const wrapper = await mountGrid(ROSTER)
    await zoneHead(wrapper, 'ops').find('[data-testid="zone-remove"]').trigger('click')
    await clickTile(wrapper, 'gamma')
    expect(tagWrites).toEqual([])
  })

  it('removing the last member says the department is gone and ends the mode; Undo brings it back', async () => {
    const wrapper = await mountGrid(ROSTER)
    await zoneHead(wrapper, 'sales').find('[data-testid="zone-remove"]').trigger('click')
    await clickTile(wrapper, 'gamma')
    expect(tagWrites).toEqual([{ agent: 'gamma', tags: [] }])
    expect(zoneHead(wrapper, 'sales')).toBeUndefined()
    expect(wrapper.find('.gv-assignbanner').exists()).toBe(false)
    const toast = wrapper.find('.gv-orgtoast')
    expect(toast.text()).toContain('gamma removed from sales')
    expect(toast.text()).toContain('No other agent here is in sales, so its zone is gone')

    await toast.find('button.undo').trigger('click')
    await flushPromises()
    expect(tagsOf('gamma')).toEqual(['dept-sales'])
    expect(zoneHead(wrapper, 'sales')).toBeDefined()
  })

  it('a refused save names the problem and keeps the agent in the department', async () => {
    const wrapper = await mountGrid(ROSTER)
    await zoneHead(wrapper, 'ops').find('[data-testid="zone-remove"]').trigger('click')
    failNextFor.beta = 403
    await clickTile(wrapper, 'beta')
    const toast = wrapper.find('.gv-orgtoast')
    expect(toast.classes()).toContain('error')
    expect(toast.text()).toContain('owner access to beta')
    expect(tagsOf('beta')).toContain('dept-ops')
  })

  it('Done and Esc leave the mode; tile clicks then save nothing', async () => {
    const wrapper = await mountGrid(ROSTER)
    await zoneHead(wrapper, 'ops').find('[data-testid="zone-remove"]').trigger('click')
    await buttonByText(wrapper, 'Done').trigger('click')
    expect(wrapper.find('.gv-assignbanner').exists()).toBe(false)
    await clickTile(wrapper, 'beta')

    await zoneHead(wrapper, 'ops').find('[data-testid="zone-remove"]').trigger('click')
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    await nextTick()
    expect(wrapper.find('.gv-assignbanner').exists()).toBe(false)
    await clickTile(wrapper, 'alpha')
    expect(tagWrites).toEqual([])
  })

  it('the armed button reads as pressed, and pressing it again ends the mode', async () => {
    const wrapper = await mountGrid(ROSTER)
    const btn = () => zoneHead(wrapper, 'ops').find('[data-testid="zone-remove"]')
    expect(btn().attributes('aria-pressed')).toBe('false')
    await btn().trigger('click')
    expect(btn().attributes('aria-pressed')).toBe('true')
    expect(zoneHead(wrapper, 'sales').find('[data-testid="zone-remove"]').attributes('aria-pressed')).toBe('false')
    await btn().trigger('click')
    expect(btn().attributes('aria-pressed')).toBe('false')
    expect(wrapper.find('[data-testid="remove-banner"]').exists()).toBe(false)
    await clickTile(wrapper, 'beta')
    expect(tagWrites).toEqual([])
  })

  it('dragging a member far outside its zone only moves it — the department is kept', async () => {
    const wrapper = await mountGrid(ROSTER)
    const store = useFleetGridStore()
    const before = { ...store.layout.beta }
    await dragTile(wrapper, 'beta', 3000, 2000)
    expect(store.layout.beta).not.toEqual(before)
    expect(tagWrites).toEqual([])
    expect(tagsOf('beta')).toContain('dept-ops')
    // and the zone follows the tile: it is still drawn, still with two members
    expect(zoneHead(wrapper, 'ops').find('.zstat').text()).toContain('2 agents')
  })

  describe('the removed tile leaves the zone box at once', () => {
    // ops is drawn around alpha (0,0) and delta (2,0); beta sits between them,
    // so the box still covers beta's cell once beta is out of ops.
    const ROW = [
      { name: 'alpha', tags: ['dept-ops'] },
      { name: 'beta', tags: ['dept-ops', 'reports-to-alpha'] },
      { name: 'delta', tags: ['dept-ops'] },
      { name: 'gamma', tags: ['dept-sales'] },
    ]
    async function mountRow() {
      const wrapper = await mountGrid(ROW)
      const store = useFleetGridStore()
      store.layout = {
        ...store.layout,
        alpha: { c: 0, r: 0 },
        beta: { c: 1, r: 0 },
        delta: { c: 2, r: 0 },
        gamma: { c: 5, r: 0 },
      }
      await nextTick()
      return { wrapper, store }
    }
    const insideOps = (p) => p.r === 0 && p.c >= 0 && p.c <= 2

    it('a member taken out of the middle of its zone moves out of the box; nothing else moves', async () => {
      const { wrapper, store } = await mountRow()
      const before = JSON.parse(JSON.stringify(store.layout))
      await zoneHead(wrapper, 'ops').find('[data-testid="zone-remove"]').trigger('click')
      await clickTile(wrapper, 'beta')
      await nextTick()

      expect(tagsOf('beta')).not.toContain('dept-ops')
      expect(insideOps(store.layout.beta), JSON.stringify(store.layout.beta)).toBe(false)
      // one tile per cell, and every other tile (agents and info tiles) where it was
      const cells = Object.values(store.layout).map((p) => `${p.c},${p.r}`)
      expect(new Set(cells).size).toBe(cells.length)
      for (const k of Object.keys(before)) {
        if (k !== 'beta') expect(store.layout[k], k).toEqual(before[k])
      }
      // it lands just below the box, in its own column
      expect(store.layout.beta).toEqual({ c: 1, r: 1 })
      // the mode stays on for the next member
      expect(wrapper.find('[data-testid="remove-banner"]').exists()).toBe(true)
    })

    it('Undo puts the tile back in its cell as well as in the department', async () => {
      const { wrapper, store } = await mountRow()
      await zoneHead(wrapper, 'ops').find('[data-testid="zone-remove"]').trigger('click')
      await clickTile(wrapper, 'beta')
      await wrapper.find('.gv-orgtoast button.undo').trigger('click')
      await flushPromises()
      expect(tagsOf('beta')).toContain('dept-ops')
      expect(store.layout.beta).toEqual({ c: 1, r: 0 })
    })

    it('a member at the edge is already outside the smaller box and stays where it is', async () => {
      const { wrapper, store } = await mountRow()
      await zoneHead(wrapper, 'ops').find('[data-testid="zone-remove"]').trigger('click')
      await clickTile(wrapper, 'delta')
      await nextTick()
      expect(tagsOf('delta')).not.toContain('dept-ops')
      expect(store.layout.delta).toEqual({ c: 2, r: 0 })
    })
  })

  it('a zone read from plain tags (no department yet) offers no removal', async () => {
    const wrapper = await mountGrid([{ name: 'alpha', tags: ['research'] }, { name: 'beta', tags: ['research'] }])
    const z = zoneHead(wrapper, 'research')
    expect(z.classes()).toContain('readonly')
    expect(z.find('[data-testid="zone-remove"]').exists()).toBe(false)
  })
})

describe('#5325 — "Group by dept" arranges around the info tiles', () => {
  it('no agent lands on an info tile, and every info tile stays where it was', async () => {
    const wrapper = await mountGrid([
      { name: 'alpha', tags: ['dept-logistics'] },
      { name: 'beta', tags: ['dept-logistics'] },
      { name: 'gamma', tags: ['dept-logistics'] },
    ])
    const store = useFleetGridStore()
    const widgetKeys = Object.keys(store.layout).filter((k) => k.startsWith('widget:'))
    expect(widgetKeys).toContain('widget:fleet-summary')
    // The person has the Fleet summary tile where the department block lands
    // (three agents pack two across: (0,0), (1,0), (0,1)).
    store.layout = {
      ...store.layout,
      alpha: { c: 4, r: 3 },
      beta: { c: 5, r: 3 },
      gamma: { c: 6, r: 3 },
      'widget:fleet-summary': { c: 0, r: 1 },
    }
    await nextTick()
    const widgetsBefore = Object.fromEntries(widgetKeys.map((k) => [k, { ...store.layout[k] }]))

    await buttonByText(wrapper, 'Group by dept').trigger('click')
    await nextTick()

    for (const k of widgetKeys) expect(store.layout[k], k).toEqual(widgetsBefore[k])
    const widgetCells = new Set(widgetKeys.map((k) => `${store.layout[k].c},${store.layout[k].r}`))
    for (const n of ['alpha', 'beta', 'gamma']) {
      expect(widgetCells.has(`${store.layout[n].c},${store.layout[n].r}`), n).toBe(false)
    }
    // no two occupants of any kind share a cell
    const cells = Object.values(store.layout).map((p) => `${p.c},${p.r}`)
    expect(new Set(cells).size).toBe(cells.length)
  })
})
