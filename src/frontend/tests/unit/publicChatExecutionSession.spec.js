// @vitest-environment jsdom
/**
 * abilityai/trinity-enterprise#1436 — the public chat page sends the visitor's
 * session with the turn's status poll and its activity stream.
 *
 * On a link whose agent requires an email, `GET /api/public/executions/
 * {token}/{id}/status` and `.../stream` take the visitor's session as the
 * `session_token` query parameter, the same way Stop already sends it. An open
 * link has no session and sends none.
 *
 * A 401 from either request means the session ended while the turn ran. The
 * page does what it does for every other route that checks the session
 * (#3406): the verify card with the reason. The turn finishes server-side and
 * the transcript reloads once the visitor verifies again, so the sent words
 * are not put back in the input and the poll stops.
 *
 * MOUNTED, with `axios` stubbed by URL (the harness of
 * `publicLinkSessionExpiry.spec.js`) and `fetch` stubbed for the stream.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick } from 'vue'

const routes = vi.hoisted(() => ({ get: null, post: null, delete: null }))

vi.mock('axios', () => {
  const instance = {
    get: vi.fn((...a) => routes.get(...a)),
    post: vi.fn((...a) => routes.post(...a)),
    delete: vi.fn((...a) => routes.delete(...a)),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
  }
  return { default: { ...instance, create: vi.fn(() => instance) } }
})
vi.mock('vue-router', () => ({
  useRoute: () => ({ params: { token: 'tok' }, query: {} }),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}))

import axios from 'axios'
import PublicChat from '../../src/views/PublicChat.vue'

const KEY = 'public_session_tok'
const NOTICE = 'Session expired. Please verify your email again.'
const INTRO = 'Hello, I am Fin. I help with invoices.'
const EMAIL_LINK = { data: { valid: true, agent_available: true, require_email: true, agent_name: 'fin' } }
const OPEN_LINK = { data: { valid: true, agent_available: true, require_email: false, agent_name: 'fin' } }
const RUNNING = { data: { execution_id: 'e1', status: 'running' } }
const ACCEPTED = { data: { status: 'accepted', execution_id: 'e1', async_mode: true } }

const failure = (status) => Object.assign(new Error(`Request failed with status code ${status}`), {
  response: { status, data: { detail: 'refused' } },
})
const reject = (status) => () => Promise.reject(failure(status))

function answer(table, url, ...rest) {
  for (const [pattern, reply] of Object.entries(table)) {
    if (url.includes(pattern)) return typeof reply === 'function' ? reply(url, ...rest) : reply
  }
  return { data: {} }
}

function serve({ get = {}, post = {} } = {}) {
  routes.get = vi.fn(async (url, ...rest) => answer(get, url, ...rest))
  routes.post = vi.fn(async (url, ...rest) => answer(post, url, ...rest))
  routes.delete = vi.fn(async () => ({ data: {} }))
}

// The stream is `fetch`, not axios. An open stream that never sends a frame.
const openStream = () => ({
  ok: true,
  status: 200,
  body: { getReader: () => ({ read: () => new Promise(() => {}), cancel: async () => {} }) },
})

const statusCalls = () => axios.get.mock.calls.map(c => c[0]).filter(u => u.includes('/status'))
const streamCalls = () => globalThis.fetch.mock.calls.map(c => c[0])

async function flush() {
  for (let i = 0; i < 4; i++) { await nextTick(); await flushPromises() }
}

const onVerifyCard = (w) => w.text().includes('Verify Your Email')
const noticeShown = (w) => w.text().includes(NOTICE)

let wrapper

// A page with one turn sent and still running; the timers are fake from here on.
async function turnInFlight({ link = EMAIL_LINK, session = 'S1', status = RUNNING, stream = openStream } = {}) {
  if (session) localStorage.setItem(KEY, session)
  serve({
    get: {
      '/api/public/link/': link,
      '/api/public/history/': { data: { messages: [] } },
      '/api/public/intro/': { data: { intro: INTRO } },
      '/status': status,
    },
    post: { '/api/public/chat/': ACCEPTED },
  })
  globalThis.fetch = vi.fn(async () => stream())
  wrapper = mount(PublicChat)
  await flush()
  // Only the timers: with `Date` faked too, Vue drops a DOM event dispatched
  // after the clock is handed back (its listener reads as attached later).
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  const turn = wrapper.vm.sendMessage('a long report')
  await vi.advanceTimersByTimeAsync(0)
  return { w: wrapper, turn }
}

const nextPoll = () => vi.advanceTimersByTimeAsync(5_000)

// Ends a turn the test left running, so no poll loop outlives the test.
async function endTurn(w) {
  w.vm.chatLoading = false
  await nextPoll()
  vi.useRealTimers()
  await flush()
}

async function verifyAgain(w, { session = 'S2' } = {}) {
  routes.post = vi.fn(async (url) => {
    if (url.includes('/verify/request')) return { data: {} }
    if (url.includes('/verify/confirm')) return { data: { verified: true, session_token: session } }
    return { data: {} }
  })
  await w.find('input[type="email"]').setValue('visitor@example.com')
  await w.find('form').trigger('submit')
  await flush()
  await w.find('input[maxlength="6"]').setValue('123456')
  await w.find('form').trigger('submit')
  await flush()
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  setActivePinia(createPinia())
})
afterEach(() => {
  wrapper?.unmount()
  wrapper = null
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('the session travels with the status poll and the stream', () => {
  it('an email link sends it as a query parameter on both', async () => {
    const { w } = await turnInFlight()
    await nextPoll()

    expect(streamCalls()).toEqual(['/api/public/executions/tok/e1/stream?session_token=S1'])
    expect(statusCalls()).toEqual(['/api/public/executions/tok/e1/status?session_token=S1'])
    await endTurn(w)
  })

  it('the value is URL-encoded', async () => {
    const { w } = await turnInFlight({ session: 'a+b/c=d e' })
    await nextPoll()

    const encoded = encodeURIComponent('a+b/c=d e')
    expect(streamCalls()).toEqual([`/api/public/executions/tok/e1/stream?session_token=${encoded}`])
    expect(statusCalls()).toEqual([`/api/public/executions/tok/e1/status?session_token=${encoded}`])
    await endTurn(w)
  })

  it('an open link sends none', async () => {
    const { w } = await turnInFlight({ link: OPEN_LINK, session: null })
    await nextPoll()

    expect(streamCalls()).toEqual(['/api/public/executions/tok/e1/stream'])
    expect(statusCalls()).toEqual(['/api/public/executions/tok/e1/status'])
    await endTurn(w)
  })
})

describe('the session ends while a turn is running', () => {
  it('a 401 on the status poll shows the verify card with the reason and stops the poll', async () => {
    const { w, turn } = await turnInFlight({ status: reject(401) })
    await nextPoll()

    expect(onVerifyCard(w)).toBe(true)
    expect(noticeShown(w)).toBe(true)
    expect(localStorage.getItem(KEY)).toBeNull()

    await nextPoll()
    await nextPoll()
    expect(statusCalls()).toHaveLength(1)

    await endTurn(w)
    await turn
    await verifyAgain(w)

    // Back in the chat: the words were sent, so they are not in the input
    // again, and the ended wait left no error behind.
    expect(onVerifyCard(w)).toBe(false)
    expect(w.find('textarea').element.value).toBe('')
    expect(w.text()).not.toContain('Request timed out')
  })

  it('a 401 on the stream shows the verify card, and the poll sends nothing without a session', async () => {
    const { w, turn } = await turnInFlight({ stream: () => ({ ok: false, status: 401 }) })

    expect(onVerifyCard(w)).toBe(true)
    expect(noticeShown(w)).toBe(true)

    await nextPoll()
    await nextPoll()
    expect(statusCalls()).toEqual([])

    await endTurn(w)
    await turn
  })

  it('a 401 on a link that was open when the page loaded shows the card too', async () => {
    // The agent's policy changed to require an email after this page loaded.
    const { w, turn } = await turnInFlight({ link: OPEN_LINK, session: null, status: reject(401) })
    await nextPoll()

    expect(onVerifyCard(w)).toBe(true)
    expect(noticeShown(w)).toBe(true)

    await endTurn(w)
    await turn
  })
})

describe('what does not change', () => {
  it('another failed poll is retried, and the reply still arrives', async () => {
    let polls = 0
    const { w, turn } = await turnInFlight({
      status: () => (++polls === 1
        ? Promise.reject(failure(502))
        : { data: { execution_id: 'e1', status: 'success', response: 'Here is the report.' } }),
    })
    await nextPoll()
    expect(onVerifyCard(w)).toBe(false)

    await nextPoll()
    vi.useRealTimers()
    await turn
    await flush()

    expect(statusCalls()).toHaveLength(2)
    expect(w.text()).toContain('Here is the report.')
  })

  it('a stream that is refused for another reason leaves the turn waiting on the poll', async () => {
    const { w } = await turnInFlight({ stream: () => ({ ok: false, status: 503 }) })
    await nextPoll()

    expect(onVerifyCard(w)).toBe(false)
    expect(statusCalls()).toHaveLength(1)
    await endTurn(w)
  })
})
