/**
 * #5125 — the Agent Overview's two run reads name their window.
 *
 * `GET /api/executions` and `GET /api/executions/stats` answer the last 24
 * hours when no `hours` is sent. The Overview read both without one, so an
 * agent whose last run was yesterday got an empty "Recent work" and was told it
 * was waiting for its first run. Both reads ask for all time (`hours: 0`):
 * "Recent work" is the last five runs whenever they were, and "has this agent
 * ever run" is the all-time count, which the list cannot give (on an agent the
 * viewer does not own, the list is the viewer's own rows).
 *
 * Pinned at the STORE, on every path that reads: open, the 30 s refresh, retry.
 * The mock answers as the routes do: no `hours` means the last 24 hours.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'

const NAME = 'scout'
// The agent's whole history: three runs, the newest three weeks old.
const OLD_RUNS = [21, 22, 30].map((days, i) => ({
  id: `old-${i}`, status: 'success', message: `Run ${i}`, triggered_by: 'manual',
  started_at: new Date(Date.now() - days * 86400000).toISOString(), duration_ms: 1000,
}))

vi.mock('axios', () => {
  const get = vi.fn(async (url, config) => {
    const allTime = config?.params?.hours === 0
    if (url === '/api/executions') return { data: allTime ? OLD_RUNS : [] }
    if (url === '/api/executions/stats') {
      return { data: { total: allTime ? OLD_RUNS.length : 0, running_count: 0, queued_count: 0 } }
    }
    return { data: null }
  })
  const instance = { get, post: vi.fn(), interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } } }
  return { default: { ...instance, create: () => instance } }
})

import axios from 'axios'
import { useAgentOverviewStore } from '../../src/stores/agentOverview'

const paramsOf = (url) => axios.get.mock.calls.filter(([u]) => u === url).map(([, config]) => config?.params)

beforeEach(() => {
  setActivePinia(createPinia())
  axios.get.mockClear()
})

describe('the run list is the last five runs, whenever they were', () => {
  it('asks for the all-time window on open', async () => {
    const store = useAgentOverviewStore()
    await store.load(NAME)
    expect(paramsOf('/api/executions')).toEqual([{ agent: NAME, limit: 5, hours: 0 }])
    expect(store.sources.recent.data.map((r) => r.id)).toEqual(['old-0', 'old-1', 'old-2'])
  })

  it('and on the 30 s refresh and on retry, never falling back to the route default', async () => {
    const store = useAgentOverviewStore()
    await store.load(NAME)
    await store.refreshLive()
    await store.retry('recent')
    expect(paramsOf('/api/executions')).toEqual(Array(3).fill({ agent: NAME, limit: 5, hours: 0 }))
    expect(store.sources.recent.data).toHaveLength(3)
  })
})

describe('whether the agent has ever run is the all-time count', () => {
  it('reads the count for all time, with what is running and queued now', async () => {
    const store = useAgentOverviewStore()
    await store.load(NAME)
    expect(paramsOf('/api/executions/stats')).toEqual([{ agent: NAME, hours: 0 }])
    expect(store.sources.live.data).toEqual({ total: 3, running_count: 0, queued_count: 0 })
  })

  it('and on the 30 s refresh and on retry', async () => {
    const store = useAgentOverviewStore()
    await store.load(NAME)
    await store.refreshLive()
    await store.retry('live')
    expect(paramsOf('/api/executions/stats')).toEqual(Array(3).fill({ agent: NAME, hours: 0 }))
    expect(store.sources.live.data.total).toBe(3)
  })
})
