// @vitest-environment jsdom
/**
 * trinity-enterprise#1865: a turn a managed model source refused shows, in the
 * agent page's Chat tab, the refusal's own sentence — not the stored row text
 * with its `[model_source_refused]` tag in front.
 *
 * MOUNTED: the turn goes through `sendMessage`, the execution poll answers
 * `failed` with the row's error, and the assertion reads the rendered panel.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick } from 'vue'

const routes = vi.hoisted(() => ({ get: null, post: null }))

vi.mock('axios', () => {
  const instance = {
    get: vi.fn((...a) => routes.get(...a)),
    post: vi.fn((...a) => routes.post(...a)),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
  }
  return { default: { ...instance, create: vi.fn(() => instance) } }
})
vi.mock('vue-router', () => ({
  useRoute: () => ({ params: {}, query: {} }),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}))

import ChatPanel from '../../src/components/ChatPanel.vue'

const AGENT = 'fin'
const SENTENCE = "This instance's credits are used up until 00:00 UTC on 2026-12-23. " +
  'To keep going now, use your own OpenRouter key on this agent.'

let wrapper
let reply = 0


async function flush() {
  for (let i = 0; i < 4; i++) { await nextTick(); await flushPromises() }
}

// The reply arrives on the first 5 s poll; only setTimeout is faked so
// nextTick / flushPromises keep working.
async function turn(w, text) {
  const sent = w.vm.sendMessage(text)
  await flush()
  await vi.advanceTimersByTimeAsync(5000)
  await sent
  await flush()
}

function serve(error) {
  routes.get = vi.fn(async (url) => {
    if (/\/executions\//.test(url)) return { data: { status: 'failed', error } }
    return { data: [] }
  })
  routes.post = vi.fn(async () => ({ data: { execution_id: `e${++reply}` } }))
}

async function chatPanel() {
  wrapper = mount(ChatPanel, {
    props: { agentName: AGENT, agentStatus: 'running' },
    global: { stubs: { ModelSelector: true } },
  })
  await flush()
  return wrapper
}

beforeEach(() => {
  vi.clearAllMocks()
  reply = 0
  setActivePinia(createPinia())
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  globalThis.fetch = vi.fn(async () => { throw new Error('no SSE in this spec') })
})
afterEach(() => { wrapper?.unmount(); wrapper = null; vi.useRealTimers() })

describe('ChatPanel — a refused turn (trinity-enterprise#1865)', () => {
  it('shows the refusal sentence without the tag', async () => {
    serve(`[model_source_refused] ${SENTENCE}`)
    const w = await chatPanel()
    await turn(w, 'hello')

    const text = w.text()
    expect(text).toContain(SENTENCE)
    expect(text).not.toContain('[model_source_refused]')
    expect(text).not.toMatch(/try again/i)
    expect(w.vm.loading).toBe(false)
  })

  it('shows any other failure as it was stored', async () => {
    serve('[auth] token rejected')
    const w = await chatPanel()
    await turn(w, 'hello')

    expect(w.text()).toContain('[auth] token rejected')
  })
})
