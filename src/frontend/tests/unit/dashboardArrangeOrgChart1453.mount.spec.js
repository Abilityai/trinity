// @vitest-environment jsdom
/**
 * trinity-enterprise#1453 — "Arrange as org chart" sits beside Tidy up in the
 * Grid's header controls and asks the Grid to arrange itself. Mounted (#2918):
 * Dashboard shallow, the stores real, the network mocked (the harness of
 * dashboardCoreAgents1416.mount.spec.js); the Grid is a stub that exposes the
 * methods the header calls, so the click is followed to the call it makes.
 * What the Grid then does is fleetGridFirstLoad1446.mount.spec.js.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { shallowMount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import { defineComponent, h } from 'vue'

vi.hoisted(() => {
  window.matchMedia = window.matchMedia || ((q) => ({
    matches: false, media: q, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {},
  }))
})
const { axiosMock, calls } = vi.hoisted(() => ({
  axiosMock: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn(), patch: vi.fn() },
  calls: [],
}))
vi.mock('axios', () => ({
  default: Object.assign(axiosMock, {
    create: () => ({ ...axiosMock, interceptors: { request: { use() {} }, response: { use() {} } }, defaults: { headers: { common: {} } } }),
    interceptors: { request: { use() {} }, response: { use() {} } },
    defaults: { headers: { common: {} } },
  }),
}))

import Dashboard from '@/views/Dashboard.vue'
import BaseButton from '@/components/base/BaseButton.vue'
import { useNetworkStore } from '@/stores/network'

globalThis.ResizeObserver = globalThis.ResizeObserver || class { observe() {} unobserve() {} disconnect() {} }
globalThis.WebSocket = globalThis.WebSocket || class { static OPEN = 1; close() {} send() {} }

const GridStub = defineComponent({
  name: 'FleetGrid',
  setup(_, { expose }) {
    for (const m of ['tidyUp', 'resetToDefault', 'refresh', 'fitView', 'arrangeOrgChart']) expose({ [m]: () => calls.push(m) })
    return () => h('div', { class: 'grid-stub' })
  },
})

const mounted = []
beforeEach(() => {
  setActivePinia(createPinia())
  localStorage.clear()
  localStorage.setItem('token', 'tok')
  localStorage.setItem('trinity-dashboard-view', 'grid')
  calls.length = 0
  axiosMock.get.mockReset()
  axiosMock.get.mockImplementation(async (url) => (url === '/api/agents' ? { data: [{ name: 'corbin', status: 'running' }] } : { data: [] }))
  axiosMock.post.mockImplementation(async () => ({ data: {} }))
})
afterEach(async () => {
  await flushPromises()
  while (mounted.length) mounted.pop().unmount()
  await flushPromises()
})

async function mountDashboard() {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:p(.*)*', component: { template: '<div/>' } }] })
  await router.push('/'); await router.isReady()
  const w = shallowMount(Dashboard, { global: { plugins: [router], stubs: { FleetGrid: GridStub, BaseButton } } })
  mounted.push(w)
  await useNetworkStore().fetchAgents()
  await flushPromises()
  return w
}

describe('ent#1453 — "Arrange as org chart" beside Tidy up', () => {
  it('is shown on the Grid, right after Tidy up', async () => {
    const w = await mountDashboard()
    const btn = w.find('[data-testid="arrange-org-chart"]')
    expect(btn.exists()).toBe(true)
    expect(btn.text()).toBe('Arrange as org chart')
    const labels = w.findAll('button').map((b) => b.text())
    expect(labels.indexOf('Arrange as org chart')).toBe(labels.indexOf('Tidy up') + 1)
  })

  it('a click asks the Grid to arrange itself as the org chart, and nothing else', async () => {
    const w = await mountDashboard()
    await w.find('[data-testid="arrange-org-chart"]').trigger('click')
    expect(calls).toEqual(['arrangeOrgChart'])
  })

  it('is not shown outside the Grid', async () => {
    localStorage.setItem('trinity-dashboard-view', 'timeline')
    const w = await mountDashboard()
    expect(w.find('[data-testid="arrange-org-chart"]').exists()).toBe(false)
  })
})
