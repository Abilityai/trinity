// @vitest-environment jsdom
/**
 * trinity-enterprise#1872 (C7) — the facade per person: the time zone on the
 * config read, withdrawal in this tab and in the other tabs of this browser,
 * no SDK before the terms are accepted, and a 240 s renewal.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { flushPromises } from '@vue/test-utils'

vi.mock('axios', () => {
  const instance = {
    get: vi.fn(async () => ({ data: {} })),
    post: vi.fn(async () => ({ data: {} })),
    defaults: { headers: { common: {} } },
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
  }
  return { default: { ...instance, create: vi.fn(() => instance) } }
})

import * as analytics from '../../src/utils/productAnalytics'
import api from '../../src/api'

const ON = {
  offered: true, on: true, key: 'k-test', person: 'a-' + 'b'.repeat(32), instance: 'inst-1',
  relay: { path: '/api/enterprise/assistant/analytics/relay/1.2.abc', expires_at: 2 },
}
const measured = { name: 'AgentDetail', meta: { requiresAuth: true }, matched: [{ path: '/agents/:name' }], query: {} }
const termsScreen = { name: 'TermsAcceptance', meta: { requiresAuth: true }, matched: [{ path: '/terms' }], query: {} }

let reads, loadSdk, calls, timers, channels
function fakeChannelClass() {
  channels = []
  return class {
    constructor(name) { this.name = name; this.sent = []; this.onmessage = null; channels.push(this) }
    postMessage(m) {
      this.sent.push(m)
      for (const c of channels) if (c !== this && c.name === this.name && c.onmessage) c.onmessage({ data: m })
    }
    close() {}
  }
}

function setup(answer = { data: ON }, extra = {}) {
  calls = { stop: 0, forget: 0 }
  const handle = { capture() {}, record() {}, repoint() {}, stop: () => { calls.stop += 1 } }
  const chunk = { start: vi.fn(() => handle), forget: vi.fn(() => { calls.forget += 1 }) }
  reads = vi.fn(async () => answer)
  loadSdk = vi.fn(async () => chunk)
  timers = []
  analytics._configure({
    readConfig: reads, loadSdk,
    setTimer: (fn, ms) => { timers.push({ fn, ms }); return timers.length },
    clearTimer: () => {},
    Channel: fakeChannelClass(),
    ...extra,
  })
  return chunk
}

beforeEach(() => { localStorage.clear(); sessionStorage.clear() })
afterEach(() => { analytics._configure({}); vi.restoreAllMocks() })

describe('per-person facade', () => {
  it('renews the config every 240 s while on', async () => {
    expect(analytics.RENEW_MS).toBe(240 * 1000)
    setup()
    analytics.page(measured)
    await analytics.start()
    expect(timers.at(-1).ms).toBe(240 * 1000)
  })

  it('the real config read carries the browser time zone in X-Time-Zone', async () => {
    const get = vi.spyOn(api, 'get').mockResolvedValue({ data: {} })
    analytics._configure({ readConfig: undefined })
    analytics.page(measured)
    await analytics.start()
    const tz = Intl.DateTimeFormat().resolvedOptions().timeZone
    expect(get).toHaveBeenCalledWith(analytics.CONFIG_PATH, { headers: { 'X-Time-Zone': tz } })
  })

  it('on the terms screen nothing is read and the SDK is never imported', async () => {
    setup()
    analytics.page(termsScreen)
    expect(await analytics.start()).toBe(false)
    expect(reads).not.toHaveBeenCalled()
    expect(loadSdk).not.toHaveBeenCalled()
  })

  it('leaving the terms screen after accepting starts it', async () => {
    setup()
    analytics.page(termsScreen)
    await analytics.start()
    analytics.page(measured)
    await flushPromises()
    expect(loadSdk).toHaveBeenCalledTimes(1)
    expect(analytics.isRunning()).toBe(true)
  })

  it('a start answered while the person moved to the terms screen imports nothing', async () => {
    let release
    setup()
    analytics._configure({ readConfig: () => new Promise((r) => { release = r }) })
    analytics.page(measured)
    const p = analytics.start()
    analytics.page(termsScreen)
    release({ data: ON })
    expect(await p).toBe(false)
    expect(loadSdk).not.toHaveBeenCalled()
  })
})

describe('withdrawal', () => {
  it('stops the SDK in this tab, forgets what it kept and tells the other tabs', async () => {
    const chunk = setup()
    analytics.page(measured)
    await analytics.start()
    localStorage.setItem('ph_k-test_posthog', '{}')
    localStorage.setItem('__ph_opt_in_out_k-test', '0')
    localStorage.setItem('unrelated', 'kept')
    await analytics.withdraw()
    expect(analytics.isRunning()).toBe(false)
    expect(analytics.view().on).toBe(false)
    expect(calls.stop).toBe(1)
    expect(chunk.forget).toHaveBeenCalledWith('k-test')
    expect(channels[0].name).toBe('trinity-analytics')
    expect(channels[0].sent).toEqual([{ type: 'withdrawn' }])
  })

  it('a start racing a withdrawal loses', async () => {
    let release
    setup()
    analytics._configure({ readConfig: () => new Promise((r) => { release = r }) })
    analytics.page(measured)
    const p = analytics.start()
    await analytics.withdraw()
    release({ data: ON })
    expect(await p).toBe(false)
    expect(analytics.isRunning()).toBe(false)
    expect(loadSdk).not.toHaveBeenCalled()
  })

  it('a message from another tab stops this one without echoing it', async () => {
    const chunk = setup()
    analytics.page(measured)
    await analytics.start()
    analytics.listen()
    const Other = analytics._deps().Channel
    const other = new Other('trinity-analytics')
    other.postMessage({ type: 'withdrawn' })
    await flushPromises()
    expect(analytics.isRunning()).toBe(false)
    expect(chunk.forget).toHaveBeenCalledWith('k-test')
    expect(channels.filter((c) => c !== other).every((c) => c.sent.length === 0)).toBe(true)
  })

  it('without BroadcastChannel the storage marker carries it', async () => {
    const chunk = setup({ data: ON }, { Channel: null })
    analytics.page(measured)
    await analytics.start()
    analytics.listen()
    window.dispatchEvent(new StorageEvent('storage', { key: 'trinity-analytics-off', newValue: '1' }))
    await flushPromises()
    expect(analytics.isRunning()).toBe(false)
    expect(chunk.forget).toHaveBeenCalled()
  })

  it('this tab writes then removes the storage marker when BroadcastChannel is missing', async () => {
    setup({ data: ON }, { Channel: null })
    const set = vi.spyOn(Storage.prototype, 'setItem')
    const remove = vi.spyOn(Storage.prototype, 'removeItem')
    await analytics.withdraw()
    expect(set).toHaveBeenCalledWith('trinity-analytics-off', expect.any(String))
    expect(remove).toHaveBeenCalledWith('trinity-analytics-off')
  })
})
