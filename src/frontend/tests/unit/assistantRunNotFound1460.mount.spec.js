// @vitest-environment jsdom
/**
 * trinity-enterprise#1460 — two things the walk on ss-5dy5qfvy showed in the panel.
 * Mounted through the real AssistantWidget and the real store.
 *
 * 1. A run the instance cannot find. The run route answered 404 on every poll
 *    and the card said "Starting…" for 338 minutes. A minute of 404s now ends
 *    the following: the card says it could not follow the run and offers to
 *    check again, and the assistant is told once so it can go on by itself.
 *
 * 2. "Couldn't reach the assistant. Check your connection and try again." was
 *    the fallback for every error that carried no message of its own: the
 *    panel's own time limit, a proxy's error page, a page-side throw, as well
 *    as a real network drop. Only the last one is about the connection now.
 *    For a person's own message whose answer was lost (ent#1528) the cause
 *    stays, beside Send again, without advice that would send a new turn.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const ALLOWANCE = { plan: 'free', period_hours: 24, messages_left: 20, messages_limit: 25, builds_left: 0, builds_limit: 1, reached: null, resets_at: null }
const calls = []
let runAnswer     // what GET /runs/... does: a value, or a function that throws
let turnAnswer    // what POST /turn does: a value, or a function that throws

const axiosError = (fields) => Object.assign(new Error('request failed'), { isAxiosError: true }, fields)
const NOT_FOUND = () => { throw axiosError({ response: { status: 404, data: { detail: { code: 'no_such_run', message: 'No such run.' } } } }) }

vi.mock('@/api', () => {
  const respond = (method, url, body) => {
    calls.push({ method, url, body })
    if (url === '/api/enterprise/assistant/status') {
      return { available: true, contacted: true, reachable: true, plan: 'free', email: null, allowance: null, leads_setup: true,
        trial_terms: { version: 't0', url: '', accepted: 't0' }, profile_known: true }
    }
    if (url === '/api/enterprise/assistant/turn' || url === '/api/enterprise/assistant/turn/continue') {
      return typeof turnAnswer === 'function' ? turnAnswer() : (turnAnswer || { status: 'final', conversation_id: 'c1', text: 'Noted.', cards: [], allowance: ALLOWANCE })
    }
    if (url.startsWith('/api/enterprise/assistant/runs/')) return typeof runAnswer === 'function' ? runAnswer() : runAnswer
    if (url === '/api/agents') return [{ name: 'agency-research', status: 'running' }]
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
const RUN_ID = '_R72qJBlQpQ_WeB0niCCMA'      // the id of the run the walk lost (it begins with "_")
const CARD = { action: 'run', agent: 'agency-research', execution_id: RUN_ID, title: 'Writing knowledge/research-scope.md', fills: 'knowledge/research-scope.md' }
const told = () => calls.filter((c) => c.url === TURN && c.method === 'post').map((c) => c.body.message)
const polls = () => calls.filter((c) => c.url.startsWith('/api/enterprise/assistant/runs/')).length

describe('a run the panel cannot find (ent#1460)', () => {
  let wrapper
  let store

  beforeEach(async () => {
    setActivePinia(createPinia())
    localStorage.clear()
    calls.length = 0
    runAnswer = NOT_FOUND
    turnAnswer = undefined
    wrapper = mount(AssistantWidget, { attachTo: document.body })
    await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
    await flushPromises()
    store = useAssistantStore()
    store.messages.push({ id: 'm-run', role: 'assistant', content: '', cards: [{
      id: 'c-run', card: CARD, label: 'Running', note: '', state: 'making', reason: '', progress: '', picked: '', since: Date.now(), fraction: null,
    }] })
  })
  afterEach(() => {
    vi.useRealTimers()
    wrapper.unmount()
  })

  const entry = () => store.messages.find((m) => m.id === 'm-run').cards[0]
  const card = () => wrapper.findAll('[data-testid="assistant-card"]').at(-1)

  // Follows for `ms` of fake time and returns the following, still in hand.
  const followFor = async (ms, start = () => store.followRun('m-run', 'c-run', { path: '/' })) => {
    vi.useFakeTimers()
    const following = start()
    await vi.advanceTimersByTimeAsync(ms)
    return { following }      // wrapped: an async function returning the promise would wait for it
  }
  // Lets the clock run (the turn that tells the assistant waits on timers too) until
  // the following is over, for at most a minute more: a following that never ends stays in hand.
  const settle = async ({ following } = {}) => {
    let over = false
    Promise.resolve(following).then(() => { over = true })
    for (let i = 0; !over && i < 60; i++) await vi.advanceTimersByTimeAsync(1000)
    await flushPromises()
  }

  it('is still followed through less than a minute of 404s', async () => {
    const held = await followFor(40000)
    expect(entry().state).toBe('making')
    runAnswer = { status: 'success', ended: true, ok: true }
    await settle(held)
    expect(entry().state).toBe('done')
    expect(told().some((m) => m.includes(`finished (execution ${RUN_ID})`))).toBe(true)
  })

  it('after a minute of 404s says it could not follow the run, offers to check again, and tells the assistant once', async () => {
    await settle(await followFor(70000))

    expect(entry().state).toBe('lost')
    expect(polls()).toBeLessThan(30)                        // a minute, not half an hour
    expect(card().text()).not.toContain('Starting')
    expect(card().text()).toContain("Couldn't follow")
    const again = card().findAll('button').find((b) => b.text() === 'Check again')
    expect(again).toBeTruthy()

    const lines = told()
    expect(lines).toHaveLength(1)
    expect(lines[0]).toContain(RUN_ID)
    expect(lines[0]).toContain('could not follow')

    // Checking again, and still not found: the card says so again, the assistant is not told twice.
    const before = polls()
    await followFor(70000, () => { again.trigger('click') })
    await settle()
    expect(polls()).toBeGreaterThan(before)
    expect(entry().state).toBe('lost')
    expect(told()).toHaveLength(1)
  })

  it('a check again that finds the run ended follows it to its end and tells the assistant the result', async () => {
    await settle(await followFor(70000))
    expect(entry().state).toBe('lost')

    runAnswer = { status: 'success', ended: true, ok: true }
    vi.useFakeTimers()
    const again = store.recheckRun('m-run', 'c-run', { path: '/' })
    expect(entry().state).toBe('making')
    await settle({ following: again })
    expect(entry().state).toBe('done')
    expect(told().at(-1)).toContain(`finished (execution ${RUN_ID})`)
  })

  // Reloads the page the way the tests above do: the conversation is written down, the old
  // store lets go of its cards (its following stops), and a new widget and store pick it up.
  const reload = async () => {
    store.keep()
    store.messages = []
    wrapper.unmount()
    setActivePinia(createPinia())
    wrapper = mount(AssistantWidget, { attachTo: document.body })
    store = useAssistantStore()
    store.restore({ path: '/' })
    await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
  }

  it('a reload during the minute does not start the minute again', async () => {
    await followFor(40000)                     // 404s from the first poll, at 1.5 s
    expect(entry().state).toBe('making')
    await reload()
    await vi.advanceTimersByTimeAsync(16000)   // 56 s: not yet a minute since the first 404
    expect(entry().state).toBe('making')
    await vi.advanceTimersByTimeAsync(10000)   // 66 s: a minute and one poll since the first 404
    await settle()
    expect(entry().state).toBe('lost')
    expect(told()).toHaveLength(1)
  })

  it('the minute is of 404s in a row: another answer in between starts it again', async () => {
    const held = await followFor(20000)        // 20 s of 404s
    runAnswer = () => { throw axiosError({ response: { status: 500, data: 'Internal Server Error' } }) }
    await vi.advanceTimersByTimeAsync(60000)   // then a minute of 500s
    expect(entry().state).toBe('making')
    runAnswer = NOT_FOUND
    await vi.advanceTimersByTimeAsync(40000)   // 404s again, 40 s of them: not a minute in a row
    expect(entry().state).toBe('making')
    await vi.advanceTimersByTimeAsync(25000)   // now a minute of them
    await settle(held)
    expect(entry().state).toBe('lost')
  })

  it('a lost card is kept as lost across a reload, with its button', async () => {
    await settle(await followFor(70000))
    store.keep()
    wrapper.unmount()
    setActivePinia(createPinia())
    wrapper = mount(AssistantWidget, { attachTo: document.body })
    store = useAssistantStore()
    store.restore({ path: '/' })
    await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
    await flushPromises()
    expect(entry().state).toBe('lost')
    expect(card().findAll('button').some((b) => b.text() === 'Check again')).toBe(true)
  })
})

describe('a message that got no answer says why (ent#1460)', () => {
  let wrapper

  beforeEach(async () => {
    setActivePinia(createPinia())
    localStorage.clear()
    calls.length = 0
    wrapper = mount(AssistantWidget, { attachTo: document.body })
    await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
    await flushPromises()
  })
  afterEach(() => wrapper.unmount())

  const sendWith = async (answer) => {
    turnAnswer = answer
    await wrapper.get('[data-testid="assistant-input"]').setValue('run it through the front door')
    await wrapper.get('[data-testid="assistant-input"]').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    return useAssistantStore().sendError
  }
  // ent#1528: a person's own message whose answer was lost says it may be sent again, with Send again
  // (assistantOnePress1528). These words are what a line the page wrote itself says when its answer is lost.
  const noteWith = async (answer) => {
    turnAnswer = answer
    await useAssistantStore().send('run it through the front door', { path: '/' }, { shown: false })
    await flushPromises()
    return useAssistantStore().sendError
  }

  it("the panel's own time limit says the assistant took too long, not the connection", async () => {
    const said = await noteWith(() => { throw axiosError({ code: 'ECONNABORTED' }) })
    expect(said).toContain("didn't answer within 4 minutes")
    expect(said).not.toMatch(/connection/i)
  })

  it('a gateway time-out page from a proxy names the time-out and its code', async () => {
    const said = await noteWith(() => { throw axiosError({ response: { status: 504, data: '<html>Gateway Time-out</html>' } }) })
    expect(said).toContain('took too long to answer')
    expect(said).toContain('504')
    expect(said).not.toMatch(/connection/i)
  })

  it('an error page without a message names the error', async () => {
    const said = await sendWith(() => { throw axiosError({ response: { status: 500, data: 'Internal Server Error' } }) })
    expect(said).toContain('error 500')
    expect(said).not.toMatch(/connection/i)
  })

  it("the instance's own words are shown as they are", async () => {
    const said = await sendWith(() => { throw axiosError({ response: { status: 502, data: { detail: { code: 'gateway_interrupted', message: "Trinity didn't finish answering. Send that again." } } } }) })
    expect(said).toBe("Trinity didn't finish answering. Send that again.")
  })

  it('a fault in this page is not blamed on the connection', async () => {
    const said = await sendWith(() => { throw new TypeError("Cannot read properties of undefined (reading 'map')") })
    expect(said).toContain('this page')
    expect(said).not.toMatch(/connection/i)
  })

  // ent#1528: the person's own message whose answer was lost keeps its cause beside Send again. No advice to
  // try again or to ask first: Send again is the safe repeat, and a typed repeat would be a new turn.
  const LOST = 'Trinity may already have your message. Send it again to get its answer.'
  const UNSAFE = /try again|before sending that again|check your connection|ask what it did/i
  it.each([
    ["the panel's own time limit", () => { throw axiosError({ code: 'ECONNABORTED' }) }, "The assistant didn't answer within 4 minutes, so this panel stopped waiting."],
    ['a gateway time-out page from a proxy', () => { throw axiosError({ response: { status: 504, data: '<html>Gateway Time-out</html>' } }) }, 'Trinity took too long to answer (error 504), so the answer was lost on the way.'],
  ])("a person's own message lost to %s keeps its cause beside Send again", async (_, answer, cause) => {
    const said = await sendWith(answer)
    expect(said).toBe(`${cause} ${LOST}`)
    expect(said).not.toMatch(UNSAFE)
    expect(wrapper.find('[data-testid="assistant-send-again"]').exists()).toBe(true)
  })

  it("a person's own message that got no answer at all says the connection dropped, beside Send again", async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
    let said
    try {
      turnAnswer = () => { throw axiosError({ code: 'ERR_NETWORK' }) }
      await wrapper.get('[data-testid="assistant-input"]').setValue('run it through the front door')
      wrapper.get('[data-testid="assistant-input"]').trigger('keydown', { key: 'Enter' })
      for (let i = 0; i < 40; i++) {
        await flushPromises()
        await vi.advanceTimersByTimeAsync(1000)
      }
      said = useAssistantStore().sendError
    } finally {
      vi.useRealTimers()
    }
    expect(said).toBe(`The connection dropped before the answer arrived. ${LOST}`)
    expect(said).not.toMatch(UNSAFE)
  })

  it('only a request that got no answer at all is about the connection', async () => {
    // ent#1463: such a send is tried again a few times first (same turn id); the sentence comes after.
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
    try {
      turnAnswer = () => { throw axiosError({ code: 'ERR_NETWORK' }) }
      useAssistantStore().send('run it through the front door', { path: '/' }, { shown: false })
      for (let i = 0; i < 40; i++) {
        await flushPromises()
        await vi.advanceTimersByTimeAsync(1000)
      }
    } finally {
      vi.useRealTimers()
    }
    expect(useAssistantStore().sendError).toBe("Couldn't reach the assistant. Check your connection and try again.")
  })
})
