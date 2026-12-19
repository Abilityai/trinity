// @vitest-environment jsdom
/**
 * #5114 — a run that ended with no recorded cost (it died at a timeout) shows
 * "—" on its page, not "$0"; a recorded cost, including a real 0, still
 * shows as before.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { nextTick } from 'vue'

const routes = vi.hoisted(() => ({ get: null }))
vi.mock('axios', () => {
  const instance = {
    get: vi.fn((...a) => routes.get(...a)),
    post: vi.fn(async () => ({ data: {} })),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
  }
  return { default: { ...instance, create: vi.fn(() => instance) } }
})
vi.mock('vue-router', () => ({
  useRoute: () => ({ params: { name: 'fin', executionId: 'exec-1' }, query: {} }),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), back: vi.fn() }),
}))

import ExecutionDetail from '../../src/views/ExecutionDetail.vue'

async function flush() {
  for (let i = 0; i < 4; i++) { await nextTick(); await flushPromises() }
}

async function costText(over) {
  routes.get = vi.fn(async (url) => (url.endsWith('/executions/exec-1')
    ? { data: { id: 'exec-1', agent_name: 'fin', status: 'failed', message: 'x',
        triggered_by: 'manual', started_at: '2026-10-08T10:00:00Z',
        completed_at: '2026-10-08T10:01:00Z', duration_ms: 60000, response: null,
        error: 'timeout', ...over } }
    : { data: {} }))
  const w = mount(ExecutionDetail, { global: { stubs: { 'router-link': true } } })
  await flush()
  const text = w.find('[data-testid="execution-cost"]').text()
  w.unmount()
  return text
}

describe('execution page cost (#5114)', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    globalThis.fetch = vi.fn(async () => { throw new Error('no SSE in this spec') })
  })

  it('a timed-out run with no recorded cost is not "$0"', async () => {
    expect(await costText({ cost: null })).toBe('—')
  })

  it('a recorded cost still shows', async () => {
    expect(await costText({ cost: 0.168669 })).toBe('$0.17')
  })

  it('a skipped run with no recorded cost is $0', async () => {
    expect(await costText({ status: 'skipped', cost: null })).toBe('$0')
  })

  it('a recorded zero is still $0', async () => {
    expect(await costText({ cost: 0 })).toBe('$0')
  })
})
