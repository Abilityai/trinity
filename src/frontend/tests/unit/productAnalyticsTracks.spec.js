/**
 * trinity-enterprise#1872 — the store-level track() sites fire on success
 * only, with no name, id or text in what they send.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'

const track = vi.hoisted(() => vi.fn())
vi.mock('../../src/utils/productAnalytics', () => ({ track }))
const axiosPost = vi.hoisted(() => vi.fn())
vi.mock('axios', () => {
  const instance = {
    get: vi.fn(async () => ({ data: {} })), post: axiosPost, put: vi.fn(), delete: vi.fn(),
    defaults: { headers: { common: {} } },
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
  }
  return { default: { ...instance, create: vi.fn(() => instance) } }
})
const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() }))
vi.mock('../../src/api', () => ({ default: api }))

import { useAgentsStore } from '../../src/stores/agents'
import { usePrivateAccessStore } from '../../src/stores/privateAccess'
import { useAssistantStore } from '../../src/stores/assistant'

beforeEach(() => {
  setActivePinia(createPinia())
  vi.clearAllMocks()
})

describe('agent_created', () => {
  it('after the create answered, with the source and the count only', async () => {
    axiosPost.mockResolvedValueOnce({ data: { name: 'acme-secret' } })
    const store = useAgentsStore()
    store.agents = [{ name: 'a' }, { name: 'b' }]
    await store.createAgent({ name: 'acme-secret', template: 'github:org/repo' })
    expect(track).toHaveBeenCalledWith('agent_created', { source: 'template', agent_count: 3 })
    expect(JSON.stringify(track.mock.calls)).not.toContain('acme-secret')
  })

  it('not when the create failed', async () => {
    axiosPost.mockRejectedValueOnce(new Error('409'))
    await expect(useAgentsStore().createAgent({ name: 'x' })).rejects.toThrow()
    expect(track).not.toHaveBeenCalled()
  })
})

describe('private_access_asked', () => {
  it('after the ask answered, not after a refusal', async () => {
    const store = usePrivateAccessStore()
    store.follow = vi.fn()
    api.post.mockResolvedValueOnce({ data: { state: 'asked' } })
    await store.ask()
    expect(track).toHaveBeenCalledWith('private_access_asked')
    track.mockClear()
    api.post.mockRejectedValueOnce({ response: { status: 409, data: { detail: 'no' } } })
    await store.ask()
    expect(track).not.toHaveBeenCalled()
  })
})

describe('subscription', () => {
  it('subscription_page_opened when Subscribe opens the account panel; nothing when there is nothing to subscribe to', async () => {
    const store = useAssistantStore()
    store.status = { subscribing: false }
    await store.openAccount()
    expect(track).not.toHaveBeenCalled()
    store.status = { subscribing: true, plan_offered: 'grow' }
    api.get.mockResolvedValueOnce({ data: { version: '1' } })
    await store.openAccount('Dashboard')
    expect(track).toHaveBeenCalledWith('subscription_page_opened', { from: 'Dashboard' })
  })

  it('subscription_started once the start answered, never when it failed', async () => {
    const store = useAssistantStore()
    store.status = { subscribing: true, plan_offered: 'grow' }
    api.post.mockRejectedValueOnce({ response: { status: 502, data: { detail: 'down' } } })
    await store.subscribe({})
    expect(track).not.toHaveBeenCalledWith('subscription_started')
    api.post.mockResolvedValueOnce({ data: { subscribing: true } })
    await store.subscribe({})
    expect(track).toHaveBeenCalledWith('subscription_started')
  })
})
