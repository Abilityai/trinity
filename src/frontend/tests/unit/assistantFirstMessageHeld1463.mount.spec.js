// @vitest-environment jsdom
/**
 * trinity-enterprise#1463 (comment of 2026-12-07) — the first message typed right after setup,
 * with the panel on its opening question and its two choice buttons, was never sent: no user
 * bubble, no reply, no error. The same text typed again went through.
 *
 * Mounted through the real AssistantWidget and the real store. Right after setup the instance's
 * status already says the terms are agreed (setup recorded the registration here), while Trinity
 * has not received that registration yet and refuses the turn with 403 `terms_required`. The panel
 * took the bubble out and held the words in `waiting`, which only the terms box shows, and the
 * terms box is not shown to an instance that has agreed. Nothing showed the words and nothing sent
 * them. A message sent in that window is now either sent or visibly waiting, never dropped.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const ALLOWANCE = { plan: 'free', period_hours: 24, messages_left: 24, messages_limit: 25, builds_left: 0, builds_limit: 1, reached: null, resets_at: null }
const ANSWER = { status: 'final', conversation_id: 'c-first', text: 'Good, let us start from scratch.', cards: [], allowance: ALLOWANCE }
// Right after setup: registered here (accepted via registration), the assistant leads, nothing of the person's own yet.
const STATUS = {
  available: true, contacted: true, reachable: true, plan: 'free', email: null, allowance: null, leads_setup: true,
  trial_terms: { version: null, url: '', accepted: 'r1', via: 'registration' }, trial_terms_needed: false, profile_known: false,
}
const calls = []
let turns      // what each POST /turn does in order: a value, or a function that throws
let statuses   // what each GET /status answers in order; the last one stays

const axiosError = (fields) => Object.assign(new Error('request failed'), { isAxiosError: true }, fields)
const NOT_YET = () => { throw axiosError({ response: { status: 403, data: { detail: { code: 'terms_required', message: 'Agree to the terms to start.' } } } }) }

vi.mock('@/api', () => {
  const respond = (method, url, body) => {
    calls.push({ method, url, body })
    if (url === '/api/enterprise/assistant/status') return statuses.length > 1 ? statuses.shift() : statuses[0]
    if (url === '/api/enterprise/assistant/turn') {
      const next = turns.length ? turns.shift() : ANSWER
      return typeof next === 'function' ? next() : next
    }
    if (url === '/api/agents') return []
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
import { useAuthStore } from '@/stores/auth'
import { PATH_SCRATCH } from '@/utils/firstSession'

const TURN = '/api/enterprise/assistant/turn'
const posted = () => calls.filter((c) => c.url === TURN && c.method === 'post').map((c) => c.body)
const TEXT = 'I want an agent that reads my inbox'

describe('the first message after setup is sent or visibly waiting, never dropped (ent#1463)', () => {
  let wrapper

  beforeEach(async () => {
    setActivePinia(createPinia())
    localStorage.clear()
    sessionStorage.clear()
    calls.length = 0
    turns = []
    statuses = [STATUS]
    useAuthStore().isAuthenticated = true      // an admin signed in, as the panel is only shown to one
    wrapper = mount(AssistantWidget, { attachTo: document.body })
    await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
    await flushPromises()
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
  })
  afterEach(() => {
    vi.useRealTimers()
    if (!unmounted) wrapper.unmount()
    unmounted = false
  })
  let unmounted = false

  const type = async (text = TEXT) => {
    await wrapper.get('[data-testid="assistant-input"]').setValue(text)
    await wrapper.get('[data-testid="assistant-input"]').trigger('keydown', { key: 'Enter' })
    await flushPromises()
  }
  const pass = async (seconds) => {
    for (let i = 0; i < seconds; i++) {
      await flushPromises()
      await vi.advanceTimersByTimeAsync(1000)
    }
    await flushPromises()
  }

  it('the panel is on its opening question with the two choice buttons when the message is typed', () => {
    expect(wrapper.text()).toContain('Where are you starting from?')
    expect(wrapper.text()).toContain(PATH_SCRATCH)
    expect(useAssistantStore().messages).toHaveLength(1)
  })

  it('refused because Trinity has not received the registration yet: it shows as waiting, then goes', async () => {
    turns = [NOT_YET]
    await type()
    const store = useAssistantStore()
    // Right after the refusal: the words are on screen, said to be waiting, not lost.
    expect(wrapper.get('[data-testid="assistant-held"]').text()).toContain(TEXT)
    await pass(40)
    expect(posted()).toHaveLength(2)
    expect(posted()[1].message).toBe(TEXT)
    expect(store.messages.filter((m) => m.role === 'user').map((m) => m.content)).toEqual([TEXT])
    expect(store.messages.at(-1)).toMatchObject({ role: 'assistant', content: ANSWER.text })
    expect(store.waiting).toBe('')
    expect(store.sendError).toBe('')
    expect(wrapper.find('[data-testid="assistant-held"]').exists()).toBe(false)
  })

  it('still refused after every wait: it says so and the words stay on screen to send again', async () => {
    turns = Array(30).fill(NOT_YET)
    await type()
    const store = useAssistantStore()
    await pass(300)
    expect(posted().length).toBeGreaterThan(1)
    expect(posted().length).toBeLessThan(30)                 // it stopped asking
    expect(store.sending).toBe(false)
    expect(store.sendError).not.toBe('')
    expect(wrapper.text()).toContain(store.sendError)
    expect(wrapper.get('[data-testid="assistant-held"]').text()).toContain(TEXT)
    // One press sends it again once Trinity has the registration.
    turns = []
    await wrapper.get('[data-testid="assistant-held-send"]').trigger('click')
    await pass(5)
    expect(store.messages.at(-1)).toMatchObject({ role: 'assistant', content: ANSWER.text })
    expect(wrapper.find('[data-testid="assistant-held"]').exists()).toBe(false)
  })

  it('a message held while the status is read again is shown while it waits', async () => {
    // The status is re-read (the account report is still landing) after the opening is on screen.
    useAuthStore().isAuthenticated = true      // the re-read runs only for someone signed in
    const store = useAssistantStore()
    statuses = [{ ...STATUS, trial_terms: { version: 't0', url: '', accepted: null }, bind: { state: 'pending' } },
      { ...STATUS, bind: { state: 'done' } }]
    await store.loadStatus()
    await flushPromises()
    expect(store.settling).toBe(true)
    await type()
    expect(posted()).toHaveLength(0)
    expect(wrapper.get('[data-testid="assistant-held"]').text()).toContain(TEXT)
    await pass(10)
    expect(posted()).toHaveLength(1)
    expect(store.messages.at(-1)).toMatchObject({ role: 'assistant', content: ANSWER.text })
  })

  // Fix round on trinity#5028: a shown send replaces what is held; the retry never doubles it.
  it('the same words typed again while held go once: one bubble, one turn after the refused one', async () => {
    turns = [NOT_YET]
    await type()
    const store = useAssistantStore()
    expect(store.waiting).toBe(TEXT)
    await type()                                        // the person types it again before the retry
    await pass(40)
    expect(posted().map((b) => b.message)).toEqual([TEXT, TEXT])
    expect(store.messages.filter((m) => m.role === 'user').map((m) => m.content)).toEqual([TEXT])
    expect(store.waiting).toBe('')
  })

  it('different words typed while held replace the held ones: the old message never goes after the new one', async () => {
    turns = [NOT_YET]
    await type()
    const store = useAssistantStore()
    await type('Actually, start with my calendar')
    await pass(40)
    expect(posted().map((b) => b.message)).toEqual([TEXT, 'Actually, start with my calendar'])
    expect(store.waiting).toBe('')
    expect(wrapper.find('[data-testid="assistant-held"]').exists()).toBe(false)
  })

  it('signed out while held: the retry sends nothing, and the words are not left for whoever signs in next', async () => {
    turns = [NOT_YET]
    await type()
    const store = useAssistantStore()
    useAuthStore().isAuthenticated = false             // signed out before the first retry (2 s)
    await flushPromises()
    await pass(1)
    useAuthStore().isAuthenticated = true            // another admin signs in within the window
    await pass(40)
    expect(posted()).toHaveLength(1)
    expect(store.waiting).toBe('')
  })

  it('the panel torn down while held: the retry sends nothing', async () => {
    turns = [NOT_YET]
    await type()
    wrapper.unmount()
    unmounted = true
    await pass(40)
    expect(posted()).toHaveLength(1)
  })

  it('a retry that wakes signed out sends nothing, whoever started it', async () => {
    wrapper.unmount()
    unmounted = true
    const store = useAssistantStore()
    useAuthStore().isAuthenticated = false             // no panel left to watch the sign-out
    store.waiting = TEXT
    store._resendHeld({ path: '/' })
    await pass(5)
    expect(posted()).toHaveLength(0)
  })

  it('retries run out on an instance that is not handing the registration over: no promise that a minute will do', async () => {
    turns = Array(30).fill(NOT_YET)
    statuses = [{ ...STATUS, bind: null }]
    await type()
    const store = useAssistantStore()
    await pass(300)
    expect(store.sendError).not.toBe('')
    expect(store.sendError).not.toMatch(/minute/i)
    expect(store.sendError).toMatch(/won't send|not sending|isn't sending/i)
    expect(wrapper.get('[data-testid="assistant-held"]').text()).toContain(TEXT)
  })

  it('retries run out with the hand-over refused: the refusal is what the panel says', async () => {
    turns = Array(30).fill(NOT_YET)
    statuses = [{ ...STATUS, bind: { state: 'registration_refused', code: 'x', message: 'Trinity refused this registration.' } }]
    await type()
    await pass(300)
    expect(useAssistantStore().sendError).toBe('Trinity refused this registration.')
  })
})
