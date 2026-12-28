// @vitest-environment jsdom
/**
 * trinity-enterprise#1872 — the product analytics facade.
 *
 * Inert unless the private module says on: the config read is the only
 * request, the SDK chunk is never imported, track() and page() do nothing.
 * When on: the chunk is imported once, recording follows the screen, the
 * ticket is renewed, and an off answer, a failed read, a chunk that will not
 * load or a sign-out stops everything. The router's afterEach and main.js's
 * store binding are driven through the real router and the real store.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

vi.mock('axios', () => {
  const instance = {
    get: vi.fn(async () => ({ data: {} })),
    post: vi.fn(async () => ({ data: {} })),
    defaults: { headers: { common: {} } },
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
  }
  return { default: { ...instance, create: vi.fn(() => instance) } }
})
const Blank = { default: { render: () => null } }
vi.mock('../../src/views/Portal.vue', () => Blank)
vi.mock('../../src/views/AgentDetail.vue', () => Blank)
vi.mock('../../src/views/Dashboard.vue', () => Blank)
vi.mock('../../src/views/Settings.vue', () => Blank)
vi.mock('../../src/views/PublicChat.vue', () => Blank)
vi.mock('../../src/views/SharedCanvas.vue', () => Blank)

import * as analytics from '../../src/utils/productAnalytics'
import router from '../../src/router'
import { useAuthStore } from '../../src/stores/auth'
import { useClientPortalStore } from '../../src/stores/clientPortal'
import { useProductAnalyticsStore } from '../../src/stores/productAnalytics'

const ON = {
  offered: true, on: true, key: 'k-test', person: 'p-ref', instance: 'inst-1',
  relay: { path: '/api/enterprise/assistant/analytics/relay/1.2.abc', expires_at: 2 },
}

function fakeSdk() {
  const calls = { capture: [], record: [], repoint: [], stop: 0, where: null, config: null }
  const handle = {
    capture: (n, p) => calls.capture.push([n, p]),
    record: (on) => calls.record.push(on),
    repoint: (path) => calls.repoint.push(path),
    stop: () => { calls.stop += 1 },
  }
  const chunk = { start: vi.fn((config, where) => { calls.where = where; calls.config = config; return handle }) }
  return { chunk, calls }
}

let reads, loadSdk, sdk, timers
function setup(answers) {
  reads = vi.fn(async () => {
    const next = answers.length > 1 ? answers.shift() : answers[0]
    if (next instanceof Error) throw next
    return next
  })
  sdk = fakeSdk()
  loadSdk = vi.fn(async () => sdk.chunk)
  timers = []
  analytics._configure({
    readConfig: reads, loadSdk,
    setTimer: (fn, ms) => { timers.push({ fn, ms }); return timers.length },
    clearTimer: () => {},
  })
}

const measuredRoute = { name: 'AgentDetail', meta: { requiresAuth: true }, matched: [{ path: '/agents/:name' }], query: { tab: 'files' } }

beforeEach(() => {
  setActivePinia(createPinia())
})
afterEach(() => {
  analytics._configure({})
  vi.restoreAllMocks()
  localStorage.clear()
})

describe('off: inert', () => {
  it.each([
    ['not offered', { data: { offered: false, on: false } }],
    ['offered, key withheld', { data: { offered: true, on: false } }],
    ['the relay off signal on the read', { data: ON, headers: { 'x-analytics-relay': 'off' } }],
    ['an OSS build: 404', new Error('404')],
    ['on but no relay', { data: { ...ON, relay: null } }],
    ['on but a relay off this instance', { data: { ...ON, relay: { path: 'https://elsewhere.example/x' } } }],
  ])('%s: one read, no chunk, no sends', async (_label, answer) => {
    setup([answer])
    expect(await analytics.start()).toBe(false)
    expect(reads).toHaveBeenCalledTimes(1)
    expect(loadSdk).not.toHaveBeenCalled()
    expect(analytics.isRunning()).toBe(false)
    expect(analytics.track('chat_sent', { surface: 'agent' })).toBe(false)
    expect(analytics.page(measuredRoute)).toBe(false)
    expect(timers).toEqual([])
  })
})

describe('on', () => {
  it('imports the chunk once, identifies by the opaque reference, and renews before the ticket ends', async () => {
    setup([{ data: ON }])
    expect(await analytics.start()).toBe(true)
    expect(loadSdk).toHaveBeenCalledTimes(1)
    expect(sdk.calls.config).toEqual(ON)
    expect(timers.at(-1).ms).toBe(analytics.RENEW_MS)
    expect(analytics.RENEW_MS).toBeLessThan(15 * 60 * 1000)
    // The renewal re-points the same SDK at the fresh ticket; nothing is imported again.
    reads.mockResolvedValueOnce({ data: { ...ON, relay: { path: '/api/enterprise/assistant/analytics/relay/9.9.f' } } })
    await timers.at(-1).fn()
    await flushPromises()
    expect(loadSdk).toHaveBeenCalledTimes(1)
    expect(sdk.calls.repoint).toEqual(['/api/enterprise/assistant/analytics/relay/9.9.f'])
  })

  it('overlapping starts share one read', async () => {
    setup([{ data: ON }])
    await Promise.all([analytics.start(), analytics.start(), analytics.start()])
    expect(reads).toHaveBeenCalledTimes(1)
    expect(loadSdk).toHaveBeenCalledTimes(1)
  })

  it('a later read that answers off stops it and resets the identity', async () => {
    setup([{ data: ON }, { data: { offered: true, on: false } }])
    await analytics.start()
    await analytics.start()
    expect(sdk.calls.stop).toBe(1)
    expect(analytics.isRunning()).toBe(false)
    expect(analytics.track('chat_sent', { surface: 'agent' })).toBe(false)
  })

  it('a failed re-read stops it too', async () => {
    setup([{ data: ON }, new Error('timeout')])
    await analytics.start()
    await analytics.start()
    expect(analytics.isRunning()).toBe(false)
    expect(sdk.calls.stop).toBe(1)
  })

  it('a chunk that will not load leaves the page inert and throws nothing', async () => {
    setup([{ data: ON }])
    loadSdk.mockRejectedValueOnce(new Error('Failed to fetch dynamically imported module'))
    expect(await analytics.start()).toBe(false)
    expect(analytics.isRunning()).toBe(false)
    expect(analytics.view().on).toBe(false)
  })

  it('a stop while the chunk loads wins', async () => {
    setup([{ data: ON }])
    let release
    loadSdk.mockImplementationOnce(() => new Promise((r) => { release = () => r(sdk.chunk) }))
    const started = analytics.start()
    await flushPromises()
    analytics.stop()
    release()
    expect(await started).toBe(false)
    expect(sdk.chunk.start).not.toHaveBeenCalled()
    expect(analytics.isRunning()).toBe(false)
  })
})

describe('what is reported, on which screen', () => {
  it('a measured screen: recording on, a page view with the route name, the template remembered', async () => {
    setup([{ data: ON }])
    await analytics.start()
    expect(analytics.page(measuredRoute)).toBe(true)
    expect(sdk.calls.record.at(-1)).toBe(true)
    expect(sdk.calls.capture).toEqual([['$pageview', { screen: 'AgentDetail', tab: 'files' }]])
    expect(sdk.calls.where.now().template).toBe('/agents/:name')
    expect(sdk.calls.where.active()).toBe(true)
  })

  it.each([
    ['Setup', { name: 'Setup', meta: { requiresAuth: false } }, {}],
    ['Login', { name: 'Login', meta: { requiresAuth: false } }, {}],
    ['a public chat link', { name: 'PublicChat', meta: { requiresAuth: false } }, {}],
    ['a shared canvas', { name: 'shared-canvas', meta: {} }, {}],
    ['a client\'s Workspace', { name: 'WorkspaceThread', meta: {} }, { platformSession: false }],
  ])('%s: recording off, nothing sent, tracks refused', async (_label, route, options) => {
    setup([{ data: ON }])
    await analytics.start()
    analytics.page(measuredRoute)
    sdk.calls.capture.length = 0
    expect(analytics.page({ ...route, matched: [{ path: '/x/:y' }] }, options)).toBe(false)
    expect(sdk.calls.record.at(-1)).toBe(false)
    expect(sdk.calls.where.active()).toBe(false)
    expect(analytics.track('workspace_topic_opened')).toBe(false)
    expect(sdk.calls.capture).toEqual([])
  })

  it('the operator\'s own Workspace session is measured', async () => {
    setup([{ data: ON }])
    await analytics.start()
    expect(analytics.page({ name: 'WorkspaceInbox', meta: {}, matched: [{ path: '/workspace/inbox' }] }, { platformSession: true })).toBe(true)
    expect(analytics.track('inbox_item_answered')).toBe(true)
  })

  it('track() sends only the cleaned properties of a listed event', async () => {
    setup([{ data: ON }])
    await analytics.start()
    analytics.page(measuredRoute)
    expect(analytics.track('agent_created', { source: 'blank', agent_count: 2, name: 'acme' })).toBe(true)
    expect(analytics.track('agent_renamed', {})).toBe(false)
    expect(sdk.calls.capture.at(-1)).toEqual(['agent_created', { source: 'blank', agent_count: 2 }])
  })
})

describe('the page view raised before the SDK loads (review #11)', () => {
  const pageviews = () => sdk.calls.capture.filter(([n]) => n === '$pageview')

  it('the latest one is kept and sent once by start(); a renew does not send it again', async () => {
    setup([{ data: ON }])
    expect(analytics.page({ name: 'Dashboard', meta: { requiresAuth: true }, matched: [{ path: '/' }] })).toBe(false)
    expect(analytics.page(measuredRoute)).toBe(false)
    expect(await analytics.start()).toBe(true)
    expect(pageviews()).toEqual([['$pageview', { screen: 'AgentDetail', tab: 'files' }]])
    await timers.at(-1).fn()
    await analytics.start()
    expect(pageviews()).toHaveLength(1)
    analytics.page(measuredRoute)
    expect(pageviews()).toHaveLength(2)
  })

  it('an unmeasured screen last before the load sends nothing', async () => {
    setup([{ data: ON }])
    analytics.page(measuredRoute)
    analytics.page({ name: 'Login', meta: { requiresAuth: false }, matched: [{ path: '/login' }] })
    await analytics.start()
    expect(pageviews()).toEqual([])
  })

  it('an off answer sends nothing; the next start that answers on sends that screen\'s page view once', async () => {
    setup([{ data: { offered: false, on: false } }, { data: ON }])
    analytics.page(measuredRoute)
    await analytics.start()
    expect(loadSdk).not.toHaveBeenCalled()
    await analytics.start()
    expect(pageviews()).toEqual([['$pageview', { screen: 'AgentDetail', tab: 'files' }]])
  })
})

describe('wiring: the real router and the store main.js binds', () => {
  function signedIn(on) {
    localStorage.setItem('token', 'T')
    localStorage.setItem('auth0_user', JSON.stringify({ email: 'op@example.com', role: 'admin' }))
    const auth = useAuthStore()
    Object.assign(auth, { isLoading: false, isAuthenticated: on, token: on ? 'T' : null,
      user: on ? { email: 'op@example.com', role: 'admin' } : null, profileVerified: true })
    return auth
  }

  beforeEach(() => {
    globalThis.fetch = vi.fn(async () => ({ json: async () => ({ setup_completed: true }) }))
  })

  it('router.afterEach sends the template\'s page view on an operator screen', async () => {
    setup([{ data: ON }])
    signedIn(true)
    await analytics.start()
    await router.push('/agents/acme-secret?tab=schedules')
    expect(sdk.calls.capture.at(-1)).toEqual(['$pageview', { screen: 'AgentDetail', tab: 'schedules' }])
    expect(sdk.calls.where.now().template).toBe('/agents/:name')
    expect(JSON.stringify(sdk.calls.capture)).not.toContain('acme-secret')
  })

  it('router.afterEach keeps a client\'s Workspace unrecorded', async () => {
    setup([{ data: ON }])
    signedIn(true)
    await analytics.start()
    await router.push('/agents/a')
    useClientPortalStore().portalToken = 'client-token'
    await router.push('/workspace/c/s_1')
    expect(sdk.calls.record.at(-1)).toBe(false)
    expect(sdk.calls.capture.at(-1)[1].screen).toBe('AgentDetail')
  })

  it('the store starts on sign-in, stops on sign-out and re-reads on focus', async () => {
    setup([{ data: ON }])
    const auth = signedIn(true)
    const store = useProductAnalyticsStore()
    const win = new EventTarget()
    store.bind(win)
    await flushPromises()
    expect(store.on).toBe(true)
    expect(store.offered).toBe(true)
    expect(analytics.isRunning()).toBe(true)

    win.dispatchEvent(new Event('focus'))
    await flushPromises()
    expect(reads).toHaveBeenCalledTimes(2)

    auth.isAuthenticated = false
    await flushPromises()
    expect(analytics.isRunning()).toBe(false)
    expect(sdk.calls.stop).toBe(1)
    expect(store.on).toBe(false)
    expect(store.offered).toBe(false)
  })

  it('the first page view of a session leaves exactly once (review #11)', async () => {
    setup([{ data: ON }])
    signedIn(true)
    await router.push('/agents/acme?tab=schedules')
    expect(sdk.chunk.start).not.toHaveBeenCalled()
    const store = useProductAnalyticsStore()
    store.bind(new EventTarget())
    await flushPromises()
    expect(sdk.calls.capture.filter(([n]) => n === '$pageview'))
      .toEqual([['$pageview', { screen: 'AgentDetail', tab: 'schedules' }]])
  })

  it.each([
    ['not offered', { data: { offered: false, on: false } }],
    ['offered, key withheld', { data: { offered: true, on: false } }],
    ['an OSS build: 404', new Error('404')],
  ])('off (%s): a return to the tab makes no second read; signing in again does (review #5)', async (_label, answer) => {
    setup([answer])
    const auth = signedIn(true)
    const store = useProductAnalyticsStore()
    const win = new EventTarget()
    store.bind(win)
    await flushPromises()
    expect(reads).toHaveBeenCalledTimes(1)
    win.dispatchEvent(new Event('focus'))
    win.dispatchEvent(new Event('focus'))
    await flushPromises()
    expect(reads).toHaveBeenCalledTimes(1)
    expect(timers).toEqual([])
    auth.isAuthenticated = false
    await flushPromises()
    auth.isAuthenticated = true
    await flushPromises()
    expect(reads).toHaveBeenCalledTimes(2)
  })

  it('on, then a re-read answers off: later returns to the tab make no read (review #5)', async () => {
    setup([{ data: ON }, { data: { offered: false, on: false } }])
    signedIn(true)
    const store = useProductAnalyticsStore()
    const win = new EventTarget()
    store.bind(win)
    await flushPromises()
    win.dispatchEvent(new Event('focus'))
    await flushPromises()
    expect(reads).toHaveBeenCalledTimes(2)
    expect(analytics.isRunning()).toBe(false)
    win.dispatchEvent(new Event('focus'))
    await flushPromises()
    expect(reads).toHaveBeenCalledTimes(2)
  })
})

describe('fileKind', () => {
  it.each([
    ['image/png', 'image'], ['application/pdf', 'pdf'], ['text/markdown; charset=utf-8', 'text'],
    ['application/json', 'text'], ['application/zip', 'other'], ['', 'other'], [undefined, 'other'],
  ])('%s → %s', (mime, kind) => expect(analytics.fileKind(mime)).toBe(kind))
})
