// @vitest-environment jsdom
/**
 * #5126 — what the Dashboard does about the corner its three views share.
 *
 * The getting-started checklist floats bottom-left over Timeline, Grid and
 * List; the example-agents button floats bottom-right; the assistant's
 * first-visit greeting is the app's, not the page's. This mounts the Dashboard
 * and pins, per view:
 *   - the checklist is drawn above the Grid's own controls, and from 768 px up
 *     it sits above the zoom buttons ON THE GRID ONLY (List and Timeline have
 *     none, and must not change there);
 *   - the example-agents button is lifted above the legend on the Grid from
 *     768 px up only, and on a phone never reaches the assistant's button;
 *   - the Grid tells the greeting where to sit, and every other view (and
 *     leaving the page) takes that back;
 *   - the room List and Timeline leave at the end of their scroll is the
 *     checklist's measured height, one value on the column both read.
 *
 * Mounted (#2918): Dashboard shallow, the stores real, the network mocked.
 * jsdom has no layout: the offsets are Tailwind classes, read off the DOM the
 * component rendered for each view; the checklist's height is given.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { shallowMount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import { nextTick } from 'vue'

const { observers } = vi.hoisted(() => {
  window.matchMedia = (q) => ({
    matches: false, media: q, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {},
  })
  const observers = []
  globalThis.ResizeObserver = class {
    constructor(cb) { this.cb = cb; this.targets = []; this.live = true; observers.push(this) }
    observe(el) { this.targets.push(el) }
    unobserve() {}
    disconnect() { this.live = false; this.targets = [] }
  }
  return { observers }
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

import Dashboard from '@/views/Dashboard.vue'
import { useNetworkStore } from '@/stores/network'
import { useAssistantStore } from '@/stores/assistant'
import { useOnboardingStore } from '@/stores/onboarding'
import { useFirstRunStore } from '@/stores/firstRun'
import { PHONE_GREETING_BOTTOM } from '@/utils/gridOrg'

globalThis.WebSocket = globalThis.WebSocket || class { static OPEN = 1; close() {} send() {} }

const SYSTEM = { name: 'trinity-system', status: 'running', is_system: true }
const EXAMPLE = { name: 'cornelius', status: 'running' }
const MINE = { name: 'mine', status: 'running' }
const CHECKLIST = {
  items: [{ key: 'agent', title: 'Create your first agent', done: true }, { key: 'chat', title: 'Talk to it', done: false }],
  completed_count: 1, total_count: 2, complete: false, dismissed: false,
}

// The checklist card's height, as the browser would report it.
let checklistHeight = 0
Object.defineProperty(HTMLElement.prototype, 'offsetHeight', {
  configurable: true,
  get() { return this.getAttribute?.('data-testid') === 'dashboard-checklist' ? checklistHeight : 0 },
})

let wrapper
let fleet
beforeEach(() => {
  setActivePinia(createPinia())
  localStorage.clear()
  localStorage.setItem('token', 'tok')
  observers.length = 0
  checklistHeight = 46
  fleet = [SYSTEM, MINE]
  axiosMock.get.mockReset(); axiosMock.post.mockReset()
  axiosMock.get.mockImplementation(async (url) => {
    if (url === '/api/agents') return { data: fleet.map((a) => ({ ...a })) }
    if (url === '/api/enterprise/onboarding/checklist') return { data: { ...CHECKLIST } }
    return { data: [] }
  })
  axiosMock.post.mockImplementation(async () => ({ data: {} }))
})
afterEach(() => { wrapper?.unmount(); wrapper = null })

/**
 * The Dashboard in one of its views. `corner` is what App.vue decided the
 * corner of the app holds: 'help' brings the checklist, 'assistant' does not.
 */
async function mountDashboard({ view = 'grid', corner = 'help', examplesHidden = false } = {}) {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: { template: '<div/>' } }, { path: '/:p(.*)*', component: { template: '<div/>' } }] })
  await router.push('/'); await router.isReady()
  localStorage.setItem('trinity-dashboard-view', view)
  if (examplesHidden) {
    fleet = [SYSTEM, EXAMPLE]
    useFirstRunStore().seededAgents = [EXAMPLE.name]
    useAssistantStore().status = { available: true, leads_setup: true }
  }
  useAssistantStore().corner = corner
  wrapper = shallowMount(Dashboard, { global: { plugins: [router] }, attachTo: document.body })
  await useNetworkStore().fetchAgents()
  await flushPromises()
  await nextTick()
  return wrapper
}
const checklist = () => wrapper.find('[data-testid="dashboard-checklist"]')
const examples = () => wrapper.find('[data-testid="dashboard-examples-hidden"]')
const column = () => wrapper.find('[data-testid="dashboard-column"]')
const endRoom = () => column().element.style.getPropertyValue('--pane-end-room')
const setView = async (mode) => { useNetworkStore().setViewMode(mode); await flushPromises(); await nextTick() }
// The observer watching the checklist card, fired as the browser fires it after a resize.
async function resizeChecklist(height) {
  checklistHeight = height
  const live = observers.filter((o) => o.live && o.targets.includes(checklist().element))
  expect(live.length, 'one live observer on the checklist card').toBe(1)
  live[0].cb([])
  await nextTick()
}

describe('#5126 — the getting-started checklist over the three views', () => {
  it('is drawn above the Grid\'s own controls (they are z 30), below the corner buttons and menus (50)', async () => {
    await mountDashboard({ view: 'grid' })
    expect(checklist().exists()).toBe(true)
    expect(checklist().classes()).toContain('z-40')
    expect(checklist().classes()).not.toContain('z-20')
  })

  it('on the Grid, from 768 px up, sits above the zoom buttons; on a phone it keeps the corner', async () => {
    await mountDashboard({ view: 'grid' })
    // bottom-3 is the phone's; the md: pair is the 112 px offset and the height that goes with it
    expect(checklist().classes()).toEqual(expect.arrayContaining(['bottom-3', 'md:bottom-28', 'md:max-h-[min(60vh,calc(100%-8rem))]']))
  })

  it.each(['list', 'timeline'])('in the %s view nothing about it changes from 768 px up', async (view) => {
    await mountDashboard({ view })
    expect(checklist().exists()).toBe(true)
    expect(checklist().classes()).toContain('bottom-3')
    expect(checklist().classes()).toContain('max-h-[60vh]')
    expect(checklist().classes().filter((c) => c.startsWith('md:'))).toEqual([])
  })

  it('follows the view as the person switches it', async () => {
    await mountDashboard({ view: 'list' })
    expect(checklist().classes()).not.toContain('md:bottom-28')
    await setView('grid')
    expect(checklist().classes()).toContain('md:bottom-28')
    await setView('timeline')
    expect(checklist().classes()).not.toContain('md:bottom-28')
  })
})

describe('#5126 — the example-agents button', () => {
  it('on the Grid, from 768 px up, is lifted above the legend and a help button', async () => {
    await mountDashboard({ view: 'grid', corner: 'assistant', examplesHidden: true })
    expect(examples().exists()).toBe(true)
    // 5.5rem = 88 px: the legend's top edge is 44 px up, a help button's 80 px
    expect(examples().classes()).toEqual(expect.arrayContaining(['right-3', 'bottom-3', 'md:bottom-[5.5rem]']))
  })

  it('on a phone stays bottom-right, bounded so it never reaches the assistant\'s button', async () => {
    await mountDashboard({ view: 'grid', corner: 'assistant', examplesHidden: true })
    // the assistant's button ends 72 px from the left edge: 6rem keeps 12 px between them
    expect(examples().classes()).toContain('max-md:max-w-[calc(100%-6rem)]')
  })

  it.each(['list', 'timeline'])('in the %s view stays where it was at every width', async (view) => {
    await mountDashboard({ view, corner: 'assistant', examplesHidden: true })
    expect(examples().exists()).toBe(true)
    expect(examples().classes()).toEqual(expect.arrayContaining(['right-3', 'bottom-3']))
    expect(examples().classes().filter((c) => c.startsWith('md:'))).toEqual([])
  })
})

describe('#5126 — the Grid tells the assistant\'s greeting where to sit', () => {
  it('above the legend on the Grid; the usual place in the other views', async () => {
    await mountDashboard({ view: 'grid', corner: 'assistant' })
    expect(useAssistantStore().peekLift).toBe(PHONE_GREETING_BOTTOM)
    await setView('list')
    expect(useAssistantStore().peekLift).toBe(0)
    await setView('timeline')
    expect(useAssistantStore().peekLift).toBe(0)
    await setView('grid')
    expect(useAssistantStore().peekLift).toBe(PHONE_GREETING_BOTTOM)
  })

  it('leaving the Dashboard takes it back, so no other page inherits it', async () => {
    await mountDashboard({ view: 'grid', corner: 'assistant' })
    expect(useAssistantStore().peekLift).toBe(PHONE_GREETING_BOTTOM)
    wrapper.unmount(); wrapper = null
    expect(useAssistantStore().peekLift).toBe(0)
  })
})

describe('#5126 — room at the end of List and Timeline for the checklist', () => {
  it('is the checklist\'s measured height plus its 12 px offset and an 8 px gap, on the column both views read', async () => {
    await mountDashboard({ view: 'list' })
    expect(endRoom()).toBe(`${46 + 12 + 8}px`)
  })

  it('follows the card as it is expanded and collapsed', async () => {
    await mountDashboard({ view: 'timeline' })
    await resizeChecklist(218)
    expect(endRoom()).toBe(`${218 + 12 + 8}px`)
    await resizeChecklist(46)
    expect(endRoom()).toBe(`${46 + 12 + 8}px`)
  })

  it('is gone when the checklist is dismissed, and its observer with it', async () => {
    await mountDashboard({ view: 'list' })
    const card = checklist().element
    expect(endRoom()).not.toBe('')
    useOnboardingStore().dismissed = true
    await flushPromises(); await nextTick()
    expect(checklist().exists()).toBe(false)
    expect(endRoom()).toBe('')
    expect(observers.filter((o) => o.live && o.targets.includes(card))).toEqual([])
  })

  it('asks for none where there is no checklist (the assistant holds the corner)', async () => {
    await mountDashboard({ view: 'list', corner: 'assistant' })
    expect(checklist().exists()).toBe(false)
    expect(endRoom()).toBe('')
  })
})
