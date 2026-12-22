// @vitest-environment jsdom
/**
 * trinity-enterprise#1615 — a long assistant turn shown as "Trinity didn't finish answering" while it
 * still ran. Mounted through the real AssistantWidget and the real store.
 *
 * On a self-serve instance a design turn ran 5 min 33 s on the gateway. The panel gave up on the
 * turn after 260 s and the instance after 240 s, and the person was told to send it again; the turn
 * finished 93 s later, counted and charged, with nobody to show it to.
 *
 * Now every step (the message and each continue) carries its own turn id. The instance answers
 * `turn_running` for a step still running, and the panel follows it within the gateway's own limits;
 * the step being followed is kept with the conversation, so a reload picks the answer up, cards and all.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const ALLOWANCE = { plan: 'free', period_hours: 24, messages_left: 24, messages_limit: 25, builds_left: 0, builds_limit: 1, reached: null, resets_at: null }
const DESIGN_ID = '8f8f7d58-8429-4c25-be28-1e6e6bfc82dc'
const ANSWER = { status: 'final', conversation_id: 'c-long', text: 'Your team is being prepared.', cards: [], allowance: ALLOWANCE }
const WITH_JOB = { ...ANSWER, cards: [{ action: 'job', job_id: DESIGN_ID, title: 'Review team' }] }
const WORKING = { status: 'working', conversation_id: 'c-long', activity: ['Saving the design'], text: '', cards: [], allowance: ALLOWANCE }
const calls = []
let turns       // what each POST /turn does in order: a value, or a function that throws
let continues   // the same for POST /turn/continue

const axiosError = (fields) => Object.assign(new Error('request failed'), { isAxiosError: true }, fields)
const RUNNING = () => { throw axiosError({ response: { status: 409, data: { detail: { code: 'turn_running', message: 'Trinity is still answering that message.' } } } }) }
const NOT_RECEIVED = "Trinity never got that message, so nothing ran and it wasn't counted. Send that again."

vi.mock('@/api', () => {
  const next = (queue, fallback) => {
    const step = queue.length ? queue.shift() : fallback
    return typeof step === 'function' ? step() : step
  }
  const respond = (method, url, body) => {
    calls.push({ method, url, body })
    if (url === '/api/enterprise/assistant/status') {
      return { available: true, contacted: true, reachable: true, plan: 'free', email: null, allowance: null, leads_setup: true,
        trial_terms: { version: 't0', url: '', accepted: 't0' }, profile_known: true }
    }
    if (url === '/api/enterprise/assistant/turn') return next(turns, ANSWER)
    if (url === '/api/enterprise/assistant/turn/continue') return next(continues, ANSWER)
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
const CONTINUE = '/api/enterprise/assistant/turn/continue'
const KEEP_KEY = 'trinity-assistant-conversation'
const posted = (url) => calls.filter((c) => c.url === url && c.method === 'post').map((c) => c.body)

describe('a turn still running is followed, never shown as failed (ent#1615)', () => {
  let wrapper

  const open = async () => {
    wrapper = mount(AssistantWidget, { attachTo: document.body })
    await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
    await flushPromises()
  }
  const pass = async (seconds) => {
    for (let i = 0; i < seconds; i++) {
      await flushPromises()
      await vi.advanceTimersByTimeAsync(1000)
    }
    await flushPromises()
  }
  const send = async (text = 'build me a review team') => {
    await wrapper.get('[data-testid="assistant-input"]').setValue(text)
    await wrapper.get('[data-testid="assistant-input"]').trigger('keydown', { key: 'Enter' })
  }

  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
    calls.length = 0
    turns = []
    continues = []
  })
  afterEach(() => {
    vi.useRealTimers()
    wrapper?.unmount()
  })

  it('a message still running past the panel\'s old 260 s is followed until its answer comes', async () => {
    await open()
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
    turns = Array(150).fill(RUNNING)          // about seven and a half minutes of "still running"
    await send()
    await pass(300)                           // past the old limit
    const store = useAssistantStore()
    expect(store.sending).toBe(true)          // still waiting, not failed
    expect(store.sendError).toBe('')
    expect(store.activity).toBe('Still working on it')
    await pass(200)
    expect(store.sendError).toBe('')
    expect(store.messages.at(-1)).toMatchObject({ role: 'assistant', content: ANSWER.text })
    expect(new Set(posted(TURN).map((b) => b.turn_id)).size).toBe(1)
  })

  it('each continue carries a turn id of its own, and one still running is followed with it', async () => {
    await open()
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
    turns = [WORKING]
    continues = [WORKING, ...Array(100).fill(RUNNING), ANSWER]
    await send()
    await pass(400)
    const store = useAssistantStore()
    expect(store.sendError).toBe('')
    expect(store.messages.at(-1)).toMatchObject({ role: 'assistant', content: ANSWER.text })
    const ids = posted(CONTINUE).map((b) => b.turn_id)
    expect(ids.every((id) => /^[A-Za-z0-9_-]{8,64}$/.test(id))).toBe(true)
    expect(new Set(ids).size).toBe(2)                     // two steps, the second asked about again and again
    expect(posted(CONTINUE)[0].turn_id).not.toBe(posted(TURN)[0].turn_id)
  })

  it('the step being followed is kept, and after a reload its answer and cards arrive', async () => {
    await open()
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
    turns = Array(1000).fill(RUNNING)
    await send()
    await pass(10)
    const kept = JSON.parse(localStorage.getItem(KEEP_KEY))
    expect(kept.pendingStep).toMatchObject({ path: '/turn', body: { turn_id: posted(TURN)[0].turn_id } })
    const turnId = posted(TURN)[0].turn_id
    // The person closes the tab and comes back: a new page, the same browser.
    wrapper.unmount()
    vi.useRealTimers()
    setActivePinia(createPinia())
    calls.length = 0
    turns = [RUNNING, WITH_JOB]
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })   // the resumed follow waits on them
    await open()
    await pass(10)
    const store = useAssistantStore()
    expect(posted(TURN).map((b) => b.turn_id)).toEqual([turnId, turnId])   // the same step, never a new message
    const reply = store.messages.at(-1)
    expect(reply).toMatchObject({ role: 'assistant', content: ANSWER.text })
    expect(reply.cards.map((c) => [c.card.action, c.state])).toEqual([['job', 'making']])
    expect(calls.some((c) => c.method === 'get' && c.url.includes(`/jobs/${DESIGN_ID}`))).toBe(true)   // followed as after a send
    expect(store.sendError).toBe('')
    expect(JSON.parse(localStorage.getItem(KEEP_KEY)).pendingStep).toBeFalsy()
  })

  // /validate-pr on bca1239: the instance holds a step's answer for a day, so a person who comes back
  // after the 50 minutes a running step is followed still gets it, by the same turn id.
  const leaveAndComeBack = async (minutes, after) => {
    await open()
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
    turns = Array(1000).fill(RUNNING)
    await send()
    await pass(10)
    const turnId = posted(TURN)[0].turn_id
    wrapper.unmount()
    vi.useRealTimers()
    setActivePinia(createPinia())
    calls.length = 0
    turns = after
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
    vi.setSystemTime(Date.now() + minutes * 60000)
    await open()
    await pass(10)
    return turnId
  }

  it('a person who comes back 55 minutes later gets the kept answer, cards and all', async () => {
    const turnId = await leaveAndComeBack(55, [WITH_JOB])
    const store = useAssistantStore()
    expect(posted(TURN).map((b) => b.turn_id)).toEqual([turnId])          // asked once, never a new message
    const reply = store.messages.at(-1)
    expect(reply).toMatchObject({ role: 'assistant', content: ANSWER.text })
    expect(reply.cards.map((c) => [c.card.action, c.state])).toEqual([['job', 'making']])
    expect(store.sendError).toBe('')
    expect(JSON.parse(localStorage.getItem(KEEP_KEY)).pendingStep).toBeFalsy()
  })

  it('a step still running 55 minutes on is asked about once, and the person is told, not left waiting', async () => {
    const turnId = await leaveAndComeBack(55, [RUNNING, WITH_JOB])
    const store = useAssistantStore()
    expect(posted(TURN).map((b) => b.turn_id)).toEqual([turnId])          // past the 50 minutes it is no longer followed
    expect(store.sending).toBe(false)
    // trinity-enterprise#1528: the person's own message, so it is offered again as itself (Send again).
    expect(store.sendError).toBe('This panel stopped waiting while Trinity was still working on it. '
      + 'Trinity may already have your message. Send it again to get its answer.')
    expect(store.messages.at(-1).role).toBe('user')
  })

  it('the steps already done stay on screen over a reload while the turn goes on (operator ruling 2026-12-11)', async () => {
    await open()
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
    turns = [WORKING]
    continues = Array(1000).fill(RUNNING)
    await send()
    await pass(10)
    expect(wrapper.text()).toContain('Saving the design')
    wrapper.unmount()
    vi.useRealTimers()
    setActivePinia(createPinia())
    calls.length = 0
    continues = Array(1000).fill(RUNNING)
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
    await open()
    await pass(5)
    const store = useAssistantStore()
    expect(store.sending).toBe(true)
    expect(store.steps).toEqual(['Saving the design'])        // the progress made before the reload
    expect(wrapper.text()).toContain('Saving the design')
    expect(posted(TURN)).toEqual([])                         // never the message again
  })

  it('a message the gateway never got says so in its own words, and is not sent again by itself', async () => {
    await open()
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
    turns = [() => { throw axiosError({ response: { status: 502, data: { detail: { code: 'gateway_not_received', message: NOT_RECEIVED } } } }) }]
    await send()
    await pass(10)
    const store = useAssistantStore()
    expect(posted(TURN)).toHaveLength(1)
    expect(store.sendError).toBe(NOT_RECEIVED)
    expect(JSON.parse(localStorage.getItem(KEEP_KEY) || '{}').pendingStep).toBeFalsy()
  })
})
