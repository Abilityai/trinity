// @vitest-environment jsdom
/**
 * abilityai/trinity-enterprise#1752 — the execution page names where the person
 * signed in, MOUNTED. A run started over an MCP sign-in carries a sign-in grant
 * (`signin:…`) where a key run carries the key's id: the page shows the app's
 * host and no id, and never calls it an MCP key.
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

async function page(origin) {
  routes.get = vi.fn(async (url) => (url.endsWith('/executions/exec-1')
    ? { data: {
      id: 'exec-1', agent_name: 'fin', status: 'success', message: 'hi', triggered_by: 'mcp',
      started_at: '2026-12-17T10:00:00Z', completed_at: '2026-12-17T10:01:00Z', duration_ms: 60000,
      response: 'done', error: null, turn_integrity: null, ...origin,
    } }
    : { data: {} }))
  const w = mount(ExecutionDetail, { global: { stubs: { 'router-link': true } } })
  for (let i = 0; i < 4; i++) { await nextTick(); await flushPromises() }
  return w
}

const line = (w) => w.find('[data-testid="execution-credential"]').text().replace(/\s+/g, ' ')

describe('the credential line of a run', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    globalThis.fetch = vi.fn(async () => { throw new Error('no SSE in this spec') })
  })

  it('a run over a sign-in says where the person signed in, with no id', async () => {
    const w = await page({
      source_mcp_key_id: `signin:${'ab'.repeat(16)}`, source_mcp_key_name: 'claude.ai',
    })
    expect(line(w)).toBe('Signed in from:claude.ai')   // the gap is a margin
    expect(w.html()).not.toContain('signin:')
    w.unmount()
  })

  it('a run with an MCP key still names the key', async () => {
    const w = await page({ source_mcp_key_id: 'Zk3v9-QpX_1a', source_mcp_key_name: 'laptop' })
    expect(line(w)).toBe('MCP Key:laptop(Zk3v9-Qp...)')
    w.unmount()
  })
})
