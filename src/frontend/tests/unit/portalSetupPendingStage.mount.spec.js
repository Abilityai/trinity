// @vitest-environment jsdom
/**
 * ent#1201 — the Workspace stage while a member's agent is being set up.
 *
 * The first roster read after accepting can be empty: the agent is still being
 * seated or started. The roster then says `agent_setup_pending`, and the stage
 * shows one line — "Your assistant is being set up" — where the conversation
 * will mount, instead of "No agents shared with you yet". The shell re-reads the
 * roster quietly every 3 s until the flag clears, for at most 3 minutes, after
 * which it says it is taking longer. A flip of a member's progress step
 * re-reads the roster once.
 *
 * trinity-enterprise#1226: past those 3 minutes the shell keeps reading the
 * roster once a minute, up to 30 minutes, so a failure filed after the fast
 * poll ended still reaches the page. When the roster says the set-up is
 * stalled (the team has been told), the line says so at once and the slow
 * poll keeps reading, so a set-up the platform retries and finishes later
 * clears the line on the open page; otherwise the overdue line promises
 * nothing. Only one roster read is ever in flight.
 *
 * `Portal.vue` mounted for real (shallow — the harness of
 * `portalAgentLandingStage.mount.spec.js`).
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { shallowMount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'

vi.hoisted(() => {
  window.matchMedia = window.matchMedia || ((q) => ({
    matches: false, media: q, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {},
  }))
})
vi.mock('@/stores/auth', () => ({
  useAuthStore: () => ({ isAuthenticated: true, authHeader: {}, userEmail: 'me@example.com', logout: vi.fn() }),
}))
vi.mock('axios', () => {
  const mk = () => ({
    get: vi.fn(async () => ({ data: {} })), post: vi.fn(), put: vi.fn(), delete: vi.fn(),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    defaults: { headers: { common: {} } },
  })
  return {
    default: Object.assign(
      { get: vi.fn(async () => ({ data: {} })), post: vi.fn(), put: vi.fn(), delete: vi.fn(), create: mk },
      { interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
        defaults: { headers: { common: {} } } },
    ),
  }
})

import { useClientPortalStore } from '@/stores/clientPortal'
import { usePortalProgressStore } from '@/stores/portalProgress'
import Portal from '@/views/Portal.vue'

globalThis.ResizeObserver = globalThis.ResizeObserver || class { observe() {} unobserve() {} disconnect() {} }

const Blank = { template: '<div />' }
let store
let mounted = []

function arm({ pending = true, stalled = false, refresh = async () => {} } = {}) {
  store = useClientPortalStore()
  store.portalToken = 'tok'
  store.fetchRoster = vi.fn(async () => {
    store.agents = []
    store.agentSetupPending = pending
    store.agentSetupStalled = stalled
    store.error = null
    store.rosterLoaded = true
  })
  store.refreshRoster = vi.fn(refresh)
  store.fetchAllSessions = vi.fn(async () => { store.sessionsFailed = false; return [] })
  store.fetchChatState = vi.fn(async (opts) => (opts ? { state: {}, previews: {} } : {}))
  store.fetchSessions = vi.fn(async () => [])
  store.fetchAsks = vi.fn(async () => [])
  store.seedAgentRecency = vi.fn()
  store.ensureBriefing = vi.fn()
  store.loadAgentSuggestions = vi.fn()
  store.markChatRead = vi.fn(async () => {})
}

async function boot(opts) {
  arm(opts)
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/workspace', component: Blank },
      { path: '/workspace/inbox', component: Blank },
      { path: '/workspace/c/:sessionId', component: Blank },
      { path: '/workspace/r/:roomId', component: Blank },
      { path: '/workspace/a/:agentName', component: Blank },
      { path: '/login', component: Blank },
    ],
  })
  await router.push('/workspace')
  await router.isReady()
  const w = shallowMount(Portal, { global: { plugins: [router] } })
  mounted.push(w)
  await flushPromises(); await flushPromises()
  return w
}
const stageLine = (w) => w.find('[data-testid="portal-setup-pending"]')

beforeEach(() => {
  localStorage.clear()
  setActivePinia(createPinia())
  vi.useFakeTimers({ shouldAdvanceTime: true })
})
afterEach(() => {
  for (const w of mounted) w.unmount()
  mounted = []
  vi.useRealTimers()
})

describe('ent#1201 the set-up landing', () => {
  it('says the assistant is being set up instead of "none shared with you"', async () => {
    const w = await boot()
    expect(stageLine(w).exists()).toBe(true)
    expect(stageLine(w).text()).toBe('Your assistant is being set up')
    expect(w.text()).not.toContain('No agents shared with you yet')
    // The sidebar gets the same bit.
    expect(w.findAllComponents({ name: 'PortalSidebar' })[0].props('setupPending')).toBe(true)
  })

  it('without the flag the empty stage is unchanged', async () => {
    const w = await boot({ pending: false })
    expect(stageLine(w).exists()).toBe(false)
    expect(w.text()).toContain('No agents shared with you yet')
  })

  it('re-reads the roster quietly every 3 s and stops when the flag clears', async () => {
    await boot()
    expect(store.refreshRoster).not.toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(3000)
    expect(store.refreshRoster).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(3000)
    expect(store.refreshRoster).toHaveBeenCalledTimes(2)
    store.agentSetupPending = false
    await flushPromises()
    await vi.advanceTimersByTimeAsync(9000)
    expect(store.refreshRoster).toHaveBeenCalledTimes(2)
    // The full fetch ran once, at boot — never again for the poll.
    expect(store.fetchRoster).toHaveBeenCalledTimes(1)
  })

  it('ends the fast poll after three minutes and says it is taking longer', async () => {
    const w = await boot()
    await vi.advanceTimersByTimeAsync(3 * 60 * 1000 + 3000)
    const calls = store.refreshRoster.mock.calls.length
    expect(calls).toBeGreaterThan(0)
    expect(calls).toBeLessThanOrEqual(60)
    expect(stageLine(w).text()).toBe('This is taking longer than usual.')
    // The sidebar says the same thing, not "being set up" beside it.
    expect(w.findAllComponents({ name: 'PortalSidebar' })[0].props('setupOverdue')).toBe(true)
    await vi.advanceTimersByTimeAsync(30000)
    expect(store.refreshRoster.mock.calls.length).toBe(calls)
  })

  it("a member's progress step flipping re-reads the roster once", async () => {
    await boot({ pending: false })
    const progress = usePortalProgressStore()
    progress.byAgent['bob-assistant'] = { loaded: true, steps: [{ key: 'assistant_ready', state: 'in_progress' }] }
    await flushPromises()
    const before = store.refreshRoster.mock.calls.length
    progress.byAgent['bob-assistant'] = { loaded: true, steps: [{ key: 'assistant_ready', state: 'done' }] }
    await flushPromises()
    expect(store.refreshRoster.mock.calls.length).toBe(before + 1)
  })
})

describe('trinity-enterprise#1226 stalled, and the slow poll', () => {
  const MIN = 60 * 1000
  const sidebarProps = (w) => w.findAllComponents({ name: 'PortalSidebar' })[0]

  it('a stalled roster says the team has been told at once, on the stage and the sidebar', async () => {
    const w = await boot({ stalled: true })
    expect(stageLine(w).text()).toBe("We couldn't set up your assistant yet — the team has been told.")
    expect(sidebarProps(w).props('setupStalled')).toBe(true)
    expect(sidebarProps(w).props('setupPending')).toBe(true)
  })

  it('pending past the ceiling without stalled shows the overdue line, never the team line', async () => {
    const w = await boot()
    expect(stageLine(w).text()).toBe('Your assistant is being set up')
    expect(sidebarProps(w).props('setupStalled')).toBe(false)
    await vi.advanceTimersByTimeAsync(3 * MIN + 3000)
    expect(stageLine(w).text()).toBe('This is taking longer than usual.')
    await vi.advanceTimersByTimeAsync(40 * MIN)
    expect(stageLine(w).text()).toBe('This is taking longer than usual.')
    expect(w.text()).not.toContain('the team has been told')
  })

  it('reads once a minute after the fast poll and picks up a failure filed at minute 6', async () => {
    const t0 = Date.now()
    const w = await boot({
      refresh: async () => {
        // The alert is filed at minute 6, long after the fast poll ended.
        if (Date.now() - t0 >= 6 * MIN) store.agentSetupStalled = true
      },
    })
    await vi.advanceTimersByTimeAsync(3 * MIN + 1000)
    const fast = store.refreshRoster.mock.calls.length
    expect(stageLine(w).text()).toBe('This is taking longer than usual.')
    await vi.advanceTimersByTimeAsync(2 * MIN + 30000) // minute 5:31
    expect(store.refreshRoster.mock.calls.length - fast).toBe(2)
    expect(stageLine(w).text()).toBe('This is taking longer than usual.')
    // Within one slow tick of minute 6, the line says the team has been told.
    await vi.advanceTimersByTimeAsync(MIN)
    await flushPromises()
    expect(store.agentSetupStalled).toBe(true)
    expect(stageLine(w).text()).toBe("We couldn't set up your assistant yet — the team has been told.")
    expect(sidebarProps(w).props('setupStalled')).toBe(true)
    // …and the slow poll keeps its pace: one read a minute, never the full fetch.
    const settled = store.refreshRoster.mock.calls.length
    await vi.advanceTimersByTimeAsync(5 * MIN)
    expect(store.refreshRoster.mock.calls.length - settled).toBe(5)
    expect(store.fetchRoster).toHaveBeenCalledTimes(1)
  })

  it('keeps reading while stalled, so a set-up retried and finished later clears the line', async () => {
    // trinity-enterprise#1430 retries a failed set-up once its cause clears.
    // The open page learns it from its own poll, with no other trigger.
    const state = { pending: true, stalled: true }
    const w = await boot({
      stalled: true,
      refresh: async () => {
        store.agentSetupPending = state.pending
        store.agentSetupStalled = state.stalled
      },
    })
    expect(stageLine(w).text()).toBe("We couldn't set up your assistant yet — the team has been told.")
    await vi.advanceTimersByTimeAsync(3 * MIN + 1000)
    const fast = store.refreshRoster.mock.calls.length
    await vi.advanceTimersByTimeAsync(5 * MIN)
    expect(store.refreshRoster.mock.calls.length - fast).toBe(5)
    expect(stageLine(w).text()).toBe("We couldn't set up your assistant yet — the team has been told.")
    // The retry succeeds at minute 8.
    state.pending = false
    state.stalled = false
    await vi.advanceTimersByTimeAsync(MIN)
    await flushPromises()
    expect(stageLine(w).exists()).toBe(false)
    const settled = store.refreshRoster.mock.calls.length
    await vi.advanceTimersByTimeAsync(5 * MIN)
    expect(store.refreshRoster.mock.calls.length).toBe(settled)
  })

  it('a re-acceptance that clears stalled shows the overdue line, and a new failure still reaches the page', async () => {
    const state = { stalled: true }
    const w = await boot({ stalled: true, refresh: async () => { store.agentSetupStalled = state.stalled } })
    await vi.advanceTimersByTimeAsync(3 * MIN + 1000)
    state.stalled = false
    await vi.advanceTimersByTimeAsync(MIN)
    await flushPromises()
    expect(stageLine(w).text()).toBe('This is taking longer than usual.')
    state.stalled = true // the new acceptance's failure is filed
    await vi.advanceTimersByTimeAsync(MIN)
    await flushPromises()
    expect(stageLine(w).text()).toBe("We couldn't set up your assistant yet — the team has been told.")
  })

  it('only one roster read is in flight, in both phases: a read that never answers holds the next', async () => {
    let calls = 0
    await boot({ refresh: () => { calls += 1; return new Promise(() => {}) } })
    await vi.advanceTimersByTimeAsync(30000) // ten fast ticks
    expect(calls).toBe(1)
    await vi.advanceTimersByTimeAsync(5 * MIN) // into the slow phase
    expect(calls).toBe(1)
  })

  it("the phone drawer's sidebar says the same as the stage", async () => {
    const w = await boot({ stalled: true })
    const sidebars = () => w.findAllComponents({ name: 'PortalSidebar' })
    const before = sidebars().length
    const menu = w.findAll('button').filter((b) => b.text() === 'Open menu')
    expect(menu.length).toBe(1)
    await menu[0].trigger('click')
    await flushPromises()
    expect(sidebars().length).toBe(before + 1) // the drawer's copy
    const drawer = sidebars().at(-1)
    expect(drawer.props('setupPending')).toBe(true)
    expect(drawer.props('setupStalled')).toBe(true)
  })

  // The dot beside the stage line. jsdom lays nothing out, so these pin the
  // classes that decide its box; the rendered size and place are measured in
  // a browser.
  const stageDot = (w) => stageLine(w).find('span')

  it('the stage dot cannot be squeezed: it is an inline box in the text, not a flex item', async () => {
    for (const stalled of [false, true]) {
      const w = await boot({ stalled })
      const line = stageLine(w)
      expect(line.classes()).not.toContain('inline-flex')
      expect(line.classes()).not.toContain('flex')
      expect(stageDot(w).classes()).toEqual(expect.arrayContaining(['inline-block', 'w-1.5', 'h-1.5', 'rounded-full']))
    }
  })

  it('the stage dot pulses while the set-up is still going, and not once the team has been told', async () => {
    let w = await boot()
    expect(stageDot(w).classes()).toContain('motion-safe:animate-pulse')
    await vi.advanceTimersByTimeAsync(3 * MIN + 3000)
    expect(stageLine(w).text()).toBe('This is taking longer than usual.')
    expect(stageDot(w).classes()).toContain('motion-safe:animate-pulse')
    w = await boot({ stalled: true })
    expect(stageDot(w).classes().join(' ')).not.toMatch(/animate-pulse/)
  })

  it('on a wrapped stage line the dot flows with the first line of the centred text', async () => {
    const w = await boot({ stalled: true })
    expect(stageLine(w).element.firstElementChild).toBe(stageDot(w).element)
    expect(stageDot(w).classes()).toEqual(expect.arrayContaining(['inline-block', 'align-middle', 'mr-2']))
  })

  it('the slow poll stops at 30 minutes', async () => {
    await boot()
    await vi.advanceTimersByTimeAsync(3 * MIN + 1000)
    const fast = store.refreshRoster.mock.calls.length
    await vi.advanceTimersByTimeAsync(27 * MIN + 1000)
    const slow = store.refreshRoster.mock.calls.length - fast
    expect(slow).toBeGreaterThanOrEqual(26)
    expect(slow).toBeLessThanOrEqual(27)
    await vi.advanceTimersByTimeAsync(20 * MIN)
    expect(store.refreshRoster.mock.calls.length - fast).toBe(slow)
  })
})
