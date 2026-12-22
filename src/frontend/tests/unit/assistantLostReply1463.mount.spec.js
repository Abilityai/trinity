// @vitest-environment jsdom
/**
 * trinity-enterprise#1463 — the first message after setup, answered by the gateway, never shown.
 * Mounted through the real AssistantWidget and the real store.
 *
 * On a new instance, 2026-12-03, the first message was sent about 8 s after setup. The gateway
 * answered it in full (one counted message), and the browser's request to the instance got no
 * response at all, so the panel said "Couldn't reach the assistant". Sending it again would have
 * been a second counted message.
 *
 * Now each send carries a turn id, and a send that got no answer is sent again with the same id:
 * the instance hands over the answer it already gave, or says it is still answering (409
 * `turn_running`) and the panel waits for it.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const ALLOWANCE = { plan: 'free', period_hours: 24, messages_left: 24, messages_limit: 25, builds_left: 0, builds_limit: 1, reached: null, resets_at: null }
const ANSWER = { status: 'final', conversation_id: 'c-first', text: 'Hello! Here is what I can do.', cards: [], allowance: ALLOWANCE }
const calls = []
let turns     // what each POST /turn does in order: a value, or a function that throws

const axiosError = (fields) => Object.assign(new Error('request failed'), { isAxiosError: true }, fields)
const DROPPED = () => { throw axiosError({ code: 'ERR_NETWORK' }) }
const RUNNING = () => { throw axiosError({ response: { status: 409, data: { detail: { code: 'turn_running', message: 'Trinity is still answering that message.' } } } }) }

vi.mock('@/api', () => {
  const respond = (method, url, body) => {
    calls.push({ method, url, body })
    if (url === '/api/enterprise/assistant/status') {
      return { available: true, contacted: true, reachable: true, plan: 'free', email: null, allowance: null, leads_setup: true,
        trial_terms: { version: 't0', url: '', accepted: 't0' }, profile_known: true }
    }
    if (url === '/api/enterprise/assistant/turn') {
      const next = turns.length ? turns.shift() : ANSWER
      return typeof next === 'function' ? next() : next
    }
    if (url === '/api/agents') return [{ name: 'mine', status: 'running' }]
    if (url === '/api/agents/autonomy-status') return {}
    if (url === '/api/ops/schedules') return { schedules: [] }
    return {}
  }
  const client = {
    get: vi.fn(async (url) => ({ data: respond('get', url) })),
    post: vi.fn(async (url, body) => ({ data: respond('post', url, body) })),
    put: vi.fn(async (url, body) => ({ data: respond('put', url, body) })),
    delete: vi.fn(async (url) => ({ data: respond('delete', url) })),
  }
  return { default: client }
})
vi.mock('vue-router', () => ({ useRoute: () => ({ path: '/', params: {}, query: {} }), useRouter: () => ({ push: async () => {} }) }))
vi.mock('@/stores/agents', () => ({ useAgentsStore: () => ({ fetchAgents: async () => {} }) }))

import AssistantWidget from '@/components/assistant/AssistantWidget.vue'
import { useAssistantStore } from '@/stores/assistant'

const TURN = '/api/enterprise/assistant/turn'
const posted = () => calls.filter((c) => c.url === TURN && c.method === 'post').map((c) => c.body)

describe('a reply lost on the way to the browser is fetched again (ent#1463)', () => {
  let wrapper

  beforeEach(async () => {
    setActivePinia(createPinia())
    localStorage.clear()
    calls.length = 0
    turns = []
    wrapper = mount(AssistantWidget, { attachTo: document.body })
    await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
    await flushPromises()
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
  })
  afterEach(() => {
    vi.useRealTimers()
    wrapper.unmount()
  })

  const send = async (text = 'hi, what can you do?', seconds = 40) => {
    await wrapper.get('[data-testid="assistant-input"]').setValue(text)
    await wrapper.get('[data-testid="assistant-input"]').trigger('keydown', { key: 'Enter' })
    for (let i = 0; i < seconds; i++) {           // the panel's waits, a few seconds each
      await flushPromises()
      await vi.advanceTimersByTimeAsync(1000)
    }
    await flushPromises()
    return useAssistantStore()
  }

  it('the answer the instance gave is shown, not "check your connection"', async () => {
    turns = [DROPPED]
    const store = await send()
    expect(store.sendError).toBe('')
    expect(store.messages.at(-1)).toMatchObject({ role: 'assistant', content: ANSWER.text })
    expect(wrapper.text()).toContain(ANSWER.text)
    const [first, again] = posted()
    expect(posted()).toHaveLength(2)
    expect(again).toEqual(first)                 // the same send, so the instance hands over its answer
    expect(first.turn_id).toMatch(/^[A-Za-z0-9_-]{8,64}$/)
  })

  it('while the instance is still answering, the panel waits for that answer', async () => {
    turns = [DROPPED, RUNNING, RUNNING]
    const store = await send()
    expect(store.sendError).toBe('')
    expect(store.messages.at(-1)).toMatchObject({ role: 'assistant', content: ANSWER.text })
    expect(new Set(posted().map((b) => b.turn_id)).size).toBe(1)
  })

  it('an instance that stays "still answering" ends the send, in the panel\'s own words', async () => {
    // ent#1615: the panel follows a step still running within Trinity's own limits (50 minutes), not 260 s.
    turns = [DROPPED, ...Array(1100).fill(RUNNING)]
    const store = await send('hi, what can you do?', 3100)    // past the panel's longest wait
    expect(store.sending).toBe(false)
    expect(posted().length).toBeLessThan(1101)                // it stopped asking
    expect(new Set(posted().map((b) => b.turn_id)).size).toBe(1)
    // ent#1528: the person's message may be sent again as itself, under the same turn id; why it was lost stays.
    expect(store.sendError).toBe('This panel stopped waiting while Trinity was still working on it. '
      + 'Trinity may already have your message. Send it again to get its answer.')
    expect(store.sendError).not.toContain('will show here')
    expect(wrapper.find('[data-testid="assistant-send-again"]').exists()).toBe(true)
  })

  it('each new message is its own turn', async () => {
    await send('first')
    await send('second')
    const ids = posted().map((b) => b.turn_id)
    expect(ids).toHaveLength(2)
    expect(ids[0]).not.toBe(ids[1])
  })

  it('an answer with words of its own is not sent again', async () => {
    turns = [() => { throw axiosError({ response: { status: 502, data: { detail: { code: 'gateway_interrupted', message: "Trinity didn't finish answering. Send that again." } } } }) }]
    const store = await send()
    expect(posted()).toHaveLength(1)
    expect(store.sendError).toBe("Trinity didn't finish answering. Send that again.")
  })

  it('a connection that stays down still says so, after a few tries', async () => {
    turns = Array(10).fill(DROPPED)
    const store = await send()
    expect(posted()).toHaveLength(6)
    // ent#1528: it may have reached Trinity on any of those tries, so it is offered again as itself.
    expect(store.sendError).toBe('The connection dropped before the answer arrived. '
      + 'Trinity may already have your message. Send it again to get its answer.')
    expect(wrapper.find('[data-testid="assistant-send-again"]').exists()).toBe(true)
  })
})
