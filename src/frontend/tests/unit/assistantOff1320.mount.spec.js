// @vitest-environment jsdom
/**
 * trinity-enterprise#1320: the assistant is off on this instance.
 *
 * The instance's status answers `available: false` with `off: { reason,
 * message }`. The panel keeps the corner and shows that message as one line:
 * no hello, no tabs, no composer, no cards, no starters, nothing that would
 * send a message. The page words nothing itself: an `off` without a message is
 * read as no assistant at all.
 *
 * Nothing is restored, followed, kept or removed while it is off; a tab that
 * read the status before the switch was set learns it from the first refusal,
 * reads the status again and stops every follower.
 *
 * The other shape (feature off, an open-source build): the status answers 404,
 * `absent` is set and the help widget keeps the corner, as before.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'

vi.hoisted(() => {
  window.matchMedia = window.matchMedia || ((q) => ({
    matches: false, media: q, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {},
  }))
})

// Test words only: the real line is the instance's, never this repo's.
const OFF = 'Off on this instance, for this test.'
const OFF_STATUS = { available: false, off: { reason: 'do_not_track', message: OFF } }
const ON_STATUS = { available: true, contacted: true, reachable: true, plan: 'free', email: null, allowance: null, trial_terms: { version: 't0', url: '', accepted: 't0' }, profile_known: true }
const JOB = '8f8f7d58-8429-4c25-be28-1e6e6bfc82dc'
const KEEP_KEY = 'trinity-assistant-conversation'
const DNT = { response: { status: 403, data: { detail: { code: 'do_not_track', message: OFF } } } }

const calls = []
let status            // what GET /status answers: an object, or { missing: 404 }
let turns             // answers to POST /turn, in order; a `refuse` entry throws DNT
let jobPolls          // answers to the job poll, in order; a `refuse` entry throws DNT
let checklist
let brainGate = null  // when set, the brain run's status read answers only once this settles (a read in flight)
let turnGate = null   // when set, the next POST /turn answers only once this settles (a turn in flight)
let brainRun = { status: 'running' }

vi.mock('@/api', () => {
  const respond = (method, url) => {
    calls.push({ method, url })
    if (url === '/api/enterprise/assistant/status') {
      if (status.missing) throw { response: { status: status.missing, data: { detail: 'Not Found' } } }
      return { ...status }
    }
    if (url === '/api/enterprise/assistant/turn') {
      const t = turns.shift()
      if (!t || t.refuse) throw DNT
      return t
    }
    if (url === `/api/enterprise/assistant/jobs/${JOB}`) {
      const j = jobPolls.shift()
      if (j?.refuse) throw DNT
      return j || { status: 'running', steps_done: 0, steps: 3, doing: 'Working' }
    }
    if (url === '/api/enterprise/onboarding/checklist') return checklist
    if (url === '/api/agents') return [{ name: 'issue-digest', status: 'running' }]
    if (url === '/api/agents/cornelius/executions/exec-b1') return brainRun
    if (url.startsWith('/api/enterprise/assistant/')) throw DNT       // every other route of an assistant that is off
    return {}
  }
  const client = {
    get: vi.fn(async (url) => {
      if (url === '/api/agents/cornelius/executions/exec-b1' && brainGate) {
        calls.push({ method: 'get', url, inFlight: true })
        await brainGate
        return { data: brainRun }
      }
      return { data: respond('get', url) }
    }),
    post: vi.fn(async (url) => {
      if (url === '/api/enterprise/assistant/turn' && turnGate) {
        const gate = turnGate
        turnGate = null
        await gate
      }
      return { data: respond('post', url) }
    }),
    put: vi.fn(async (url) => ({ data: respond('put', url) })),
    delete: vi.fn(async (url) => ({ data: respond('delete', url) })),
  }
  return { default: client }
})
vi.mock('vue-router', async (importOriginal) => ({
  ...(await importOriginal()),
  useRoute: () => ({ path: '/', params: {}, query: {}, meta: {} }),
  useRouter: () => ({ push: async () => {} }),
}))
vi.mock('@/stores/agents', () => ({ useAgentsStore: () => ({ fetchAgents: async () => {} }) }))

import AssistantWidget from '@/components/assistant/AssistantWidget.vue'
import App from '@/App.vue'
import { useAssistantStore } from '@/stores/assistant'
import { useAuthStore } from '@/stores/auth'
import { useEnterpriseStore } from '@/stores/enterprise'

const STUBS = {
  ChatBubble: { props: ['role', 'content'], template: '<div class="bubble">{{ content }}</div>' },
  HelpChatWidget: { template: '<div data-testid="ask-tab">ask</div>' },
  'router-link': { template: '<a><slot /></a>' },
}
const assistantCalls = () => calls.filter((c) => c.url.startsWith('/api/enterprise/assistant/'))
const notStatus = () => assistantCalls().filter((c) => !(c.method === 'get' && c.url === '/api/enterprise/assistant/status'))
const posts = () => calls.filter((c) => c.method !== 'get')

let wrapper
const mountWidget = async () => {
  wrapper = mount(AssistantWidget, { attachTo: document.body, global: { stubs: STUBS } })
  await flushPromises()
}
const openPanel = async () => {
  await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
  await flushPromises()
}

beforeEach(() => {
  calls.length = 0
  status = { ...OFF_STATUS }
  turns = []
  jobPolls = []
  brainGate = null
  turnGate = null
  brainRun = { status: 'running' }
  checklist = { completed_count: 1, total_count: 2, complete: false, dismissed: false, items: [
    { key: 'first_agent_created', title: 'Create your first agent', description: 'a', done: true },
    { key: 'first_schedule_created', title: 'Put it on a schedule', description: 'It runs without you.', done: false },
  ] }
  localStorage.clear()
  sessionStorage.clear()
  setActivePinia(createPinia())
})
afterEach(() => {
  wrapper?.unmount()
  wrapper = null
  vi.useRealTimers()
})

describe('the status says the assistant is off', () => {
  // App.vue mounts the panel only once the status is in, so it is read first here too.
  beforeEach(async () => {
    await useAssistantStore().loadStatus()
  })

  it('the store says off, lights nothing, and no hello shows even when the overlay forces it', async () => {
    const store = useAssistantStore()
    expect(store.off).toEqual({ reason: 'do_not_track', message: OFF })
    expect(store.available).toBe(false)
    expect(store.unread).toBe(0)           // a first visit would otherwise light one
    expect(store.peek).toBe(false)
    await mountWidget()
    store.peek = true                       // what closing the first-run overlay does on a narrow screen
    await nextTick()
    expect(wrapper.find('[data-testid="assistant-peek"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="assistant-launcher-unread"]').exists()).toBe(false)
  })

  it('the open panel shows the line once, Getting started, and nothing that sends', async () => {
    await mountWidget()
    await openPanel()
    const panel = wrapper.get('[data-testid="assistant-panel"]')
    expect(panel.get('[data-testid="assistant-off"]').text()).toBe(OFF)
    expect(panel.text().split(OFF).length - 1).toBe(1)
    expect(panel.get('[data-testid="assistant-plan"]').text()).toBe('')
    expect(panel.find('[data-testid="assistant-setup"]').exists()).toBe(true)
    await panel.get('[data-testid="assistant-setup-toggle"]').trigger('click')
    expect(panel.find('[data-testid="assistant-setup-item-first_schedule_created"]').exists()).toBe(true)
    expect(panel.find('[data-testid="assistant-setup-help"]').exists()).toBe(false)   // "Do this with me" sends a message
    expect(panel.find('[role="radiogroup"]').exists()).toBe(false)                    // no tabs
    expect(panel.find('[data-testid="ask-tab"]').exists()).toBe(false)
    expect(panel.find('textarea').exists()).toBe(false)
    expect(panel.find('[data-testid="assistant-starters"]').exists()).toBe(false)
    expect(panel.find('[data-testid="assistant-welcome"]').exists()).toBe(false)
    expect(panel.find('[aria-label="New conversation"]').exists()).toBe(false)
    expect(useAssistantStore().messages).toEqual([])
    expect(posts()).toEqual([])
    expect(notStatus()).toEqual([])
  })

  it('every control the off panel renders sends nothing to the assistant', async () => {
    await mountWidget()
    await openPanel()
    const panel = wrapper.get('[data-testid="assistant-panel"]')
    await panel.get('[data-testid="assistant-setup-toggle"]').trigger('click')
    const controls = panel.findAll('button').map((b) => b.attributes('data-testid') || b.attributes('aria-label'))
    expect(controls).toEqual(['Close the assistant', 'assistant-setup-toggle', 'assistant-setup-dismiss'])
    for (const b of panel.findAll('button').reverse()) await b.trigger('click')   // dismiss, toggle, then collapse
    await flushPromises()
    // "Don't show this again" is this instance's own checklist write, not a message.
    expect(posts().map((c) => c.url)).toEqual(['/api/enterprise/onboarding/checklist/dismiss'])
    expect(notStatus()).toEqual([])
  })

  it('a kept conversation is neither restored nor followed nor removed', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const kept = JSON.stringify({ at: Date.now(), conversationId: 'c-old', since: null, messages: [
      { id: 'm1', role: 'user', content: 'make me a digest' },
      { id: 'm2', role: 'assistant', content: 'On it.', cards: [
        { id: 'm3', card: { action: 'job', job_id: JOB, title: 'Digest' }, state: 'making', since: Date.now() },
        { id: 'm4', card: { action: 'run', agent: 'issue-digest', execution_id: 'exec-12345', title: 'Digest' }, state: 'making', since: Date.now() },
        { id: 'm5', card: { action: 'use-claude', kind: 'api_key', agents: ['issue-digest'] }, state: 'making', since: Date.now() },
        { id: 'm6', card: { action: 'brain', agent: 'cornelius', chief: null, execution_id: 'exec-b1' }, state: 'making', since: Date.now() },
      ] },
    ] })
    localStorage.setItem(KEEP_KEY, kept)
    await mountWidget()
    await openPanel()
    await vi.advanceTimersByTimeAsync(60000)
    await flushPromises()
    expect(useAssistantStore().messages).toEqual([])
    expect(posts()).toEqual([])
    expect(notStatus()).toEqual([])
    expect(calls.filter((c) => c.url.includes('/executions/'))).toEqual([])    // the brain run is not followed either
    expect(localStorage.getItem(KEEP_KEY)).toBe(kept)
  })
})

it('an off without a message is no assistant: nothing for the page to word', async () => {
  for (const off of [{ reason: 'do_not_track', message: '' }, { reason: 'do_not_track', message: '   ' }, { reason: 'do_not_track' }]) {
    setActivePinia(createPinia())
    status = { available: false, off }
    const store = useAssistantStore()
    await store.loadStatus()
    expect(store.off).toBeNull()
    expect(store.available).toBe(false)
  }
})

describe('a tab that read the status before the switch was set', () => {
  beforeEach(async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    status = { ...ON_STATUS }
    await useAssistantStore().loadStatus()
    await mountWidget()
    await openPanel()
  })
  const say = async (text) => {
    await wrapper.get('[data-testid="assistant-input"]').setValue(text)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
  }
  const jobReads = () => calls.filter((c) => c.url === `/api/enterprise/assistant/jobs/${JOB}`).length

  it('a refused message reads the status again, shows the line, and stops the follower', async () => {
    const store = useAssistantStore()
    turns = [{ status: 'final', conversation_id: 'c1', text: 'It is being made.', cards: [{ action: 'job', job_id: JOB, title: 'Digest' }] }]
    await say('make me a digest')
    await vi.advanceTimersByTimeAsync(4100)
    expect(jobReads()).toBe(1)                      // the follower is running

    status = { ...OFF_STATUS }                      // the switch is set; the next message is refused
    turns = [{ refuse: true }]
    await say('and another')
    expect(store.absent).toBe(false)
    expect(store.sendError).toBe('')
    expect(store.off).toEqual({ reason: 'do_not_track', message: OFF })
    expect(wrapper.get('[data-testid="assistant-off"]').text()).toBe(OFF)
    expect(wrapper.find('textarea').exists()).toBe(false)
    const keptAtOff = localStorage.getItem(KEEP_KEY)
    expect(keptAtOff).toContain('make me a digest')   // the conversation is still kept
    // The refused message never reached the assistant: neither shown nor kept to come back unanswered.
    expect(store.messages.some((m) => m.content === 'and another')).toBe(false)
    expect(keptAtOff).not.toContain('and another')

    const reads = jobReads()
    await vi.advanceTimersByTimeAsync(60000)
    await flushPromises()
    expect(jobReads()).toBe(reads)                  // stopped: no poll of a refused route
    expect(calls.filter((c) => c.method === 'post' && c.url === '/api/enterprise/assistant/turn')).toHaveLength(2)
    expect(localStorage.getItem(KEEP_KEY)).toBe(keptAtOff)    // and nothing writes it while off

    // The job card was left as it stood, but the collapsed launcher does not say it is working.
    await wrapper.get('[aria-label="Close the assistant"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="assistant-launcher-busy"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="assistant-launcher"]').attributes('aria-label')).toBe('Open the Trinity assistant')
  })

  // The job ends while a later turn is in flight; that turn is then refused as off.
  // A build ticked "create when ready" is not sent, and nothing is told to the assistant.
  const DESIGN = { action: 'build', design_id: JOB, design: { title: 'Digest', agents: [{ name: 'issue-digest', job: 'Digest the issues.' }] } }
  const endsDuringARefusedTurn = async ({ auto }) => {
    const store = useAssistantStore()
    turns = [{ status: 'final', conversation_id: 'c1', text: 'It is being made.', cards: [{ action: 'job', job_id: JOB, title: 'Digest' }] }]
    await say('make me a digest')
    store.messages.find((m) => m.cards?.length).cards[0].auto = auto
    let release
    turnGate = new Promise((resolve) => { release = resolve })
    turns = [{ refuse: true }]
    await say('and another')                        // in flight
    expect(store.sending).toBe(true)
    jobPolls = [{ status: 'done', steps_done: 3, steps: 3, card: DESIGN }]
    await vi.advanceTimersByTimeAsync(4100)         // the job is done; its follower waits for the turn
    await flushPromises()
    status = { ...OFF_STATUS }
    release()                                       // the turn is refused: the assistant is off
    await flushPromises()
    expect(store.off).toEqual({ reason: 'do_not_track', message: OFF })
    await vi.advanceTimersByTimeAsync(5000)         // the follower's wait ends
    await flushPromises()
    return store
  }

  it('a build set to "create when ready" is not sent once the assistant is off', async () => {
    await endsDuringARefusedTurn({ auto: true })
    // ent#1616: the panel's own read of open designs (GET) is not a build
    expect(calls.filter((c) => c.method === 'post' && c.url.includes('/designs/'))).toEqual([])
    expect(calls.filter((c) => c.method === 'post' && c.url === '/api/enterprise/assistant/turn')).toHaveLength(2)
  })

  it("a follower's outcome is not told to the assistant once it is off", async () => {
    const store = await endsDuringARefusedTurn({ auto: false })
    expect(calls.filter((c) => c.method === 'post' && c.url === '/api/enterprise/assistant/turn')).toHaveLength(2)
    expect(store.messages.some((m) => m.role === 'note')).toBe(false)
  })

  it('a refusal after a step answered keeps the message: the assistant did receive it', async () => {
    const store = useAssistantStore()
    status = { ...OFF_STATUS }
    turns = [{ status: 'working', conversation_id: 'c1', activity: ['Reading the fleet'] }]   // the continue step is refused
    await say('a long question')
    expect(store.off).toEqual({ reason: 'do_not_track', message: OFF })
    expect(calls.filter((c) => c.url === '/api/enterprise/assistant/turn/continue')).toHaveLength(1)
    expect(store.messages.some((m) => m.content === 'a long question')).toBe(true)
  })

  it("a follower's refused poll turns the panel off the same way", async () => {
    const store = useAssistantStore()
    turns = [{ status: 'final', conversation_id: 'c1', text: 'It is being made.', cards: [{ action: 'job', job_id: JOB, title: 'Digest' }] }]
    await say('make me a digest')
    status = { ...OFF_STATUS }
    jobPolls = [{ refuse: true }]
    await vi.advanceTimersByTimeAsync(4100)
    await flushPromises()
    expect(store.off).toEqual({ reason: 'do_not_track', message: OFF })
    expect(store.absent).toBe(false)
    const reads = jobReads()
    await vi.advanceTimersByTimeAsync(60000)
    await flushPromises()
    expect(jobReads()).toBe(reads)
    expect(calls.filter((c) => c.method === 'post' && c.url === '/api/enterprise/assistant/turn')).toHaveLength(1)
  })
})

it('stale tab: a brain follower stops after its in-flight agent read and tells the assistant nothing', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  localStorage.setItem(KEEP_KEY, JSON.stringify({ at: Date.now(), conversationId: 'c1', since: null, messages: [
    { id: 'm1', role: 'user', content: 'set up the brain' },
    { id: 'm2', role: 'assistant', content: '', cards: [
      { id: 'm3', card: { action: 'brain', agent: 'cornelius', chief: null, execution_id: 'exec-b1' }, state: 'making', progress: '', since: Date.now() },
    ] },
  ] }))
  status = { ...ON_STATUS }
  const store = useAssistantStore()
  await store.loadStatus()
  let release
  brainGate = new Promise((resolve) => { release = resolve })
  await mountWidget()                               // restore() starts following the brain's run
  await openPanel()
  await vi.advanceTimersByTimeAsync(1600)
  expect(calls.filter((c) => c.inFlight)).toHaveLength(1)   // its agent read is in flight

  status = { ...OFF_STATUS }                        // the switch is set; the next message is refused
  turns = [{ refuse: true }]
  await wrapper.get('[data-testid="assistant-input"]').setValue('hello')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(store.off).toEqual({ reason: 'do_not_track', message: OFF })
  const at = calls.length

  brainRun = { status: 'success' }                  // the read comes back: the run has ended
  release()
  await flushPromises()
  await vi.advanceTimersByTimeAsync(60000)
  await flushPromises()
  const after = calls.slice(at)
  expect(after.filter((c) => c.url === '/api/onboarding/brain')).toEqual([])            // stopped before reading the brain
  expect(after.filter((c) => c.url.includes('/executions/'))).toEqual([])               // and polls no more
  expect(calls.filter((c) => c.method === 'post' && c.url === '/api/enterprise/assistant/turn')).toHaveLength(1)   // no comeBack
  expect(store.messages.find((m) => m.id === 'm2').cards[0].state).toBe('making')
})

// ent#1449 (merged from dev) follows a build the reload caught by reading the agent API, which never
// answers that the assistant is off: like the brain follower, it asks after every read.
it('stale tab: a build the reload caught stops being read back once the assistant is off, and is not offered again', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  const design = { title: 'Pair', summary: 's', to_do_after: [],
    agents: ['pair-a', 'pair-b'].map((name) => ({ name, job: 'work', credentials: [], schedule: null, calls: [] })) }
  localStorage.setItem(KEEP_KEY, JSON.stringify({ at: Date.now(), conversationId: 'c1', since: null, messages: [
    { id: 'm1', role: 'user', content: 'build it' },
    { id: 'm2', role: 'assistant', content: '', cards: [
      { id: 'm3', card: { action: 'build', design_id: 'd-1', design }, label: 'Build "Pair"', state: 'running', since: Date.now() },
    ] },
  ] }))
  status = { ...ON_STATUS }
  const store = useAssistantStore()
  await store.loadStatus()
  await mountWidget()                               // restore() follows the build: none of its agents there yet
  await openPanel()
  const agentReads = () => calls.filter((c) => c.url === '/api/agents').length
  await vi.advanceTimersByTimeAsync(5100)
  expect(store.messages.find((m) => m.id === 'm2').cards[0].state).toBe('making')

  status = { ...OFF_STATUS }                        // the switch is set; the next message is refused
  turns = [{ refuse: true }]
  await wrapper.get('[data-testid="assistant-input"]').setValue('hello')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(store.off).toEqual({ reason: 'do_not_track', message: OFF })
  const reads = agentReads()

  await vi.advanceTimersByTimeAsync(11 * 60000)     // past the build's own ten minutes from the press
  await flushPromises()
  expect(agentReads()).toBe(reads)                  // read back no more
  expect(store.messages.find((m) => m.id === 'm2').cards[0].state).toBe('making')   // not turned back into a live Build
  expect(calls.filter((c) => c.method === 'post' && c.url === '/api/enterprise/assistant/turn')).toHaveLength(1)   // no comeBack
})

// ent#1460 (merged from dev): "Check again" on a run the card could not follow starts a follower; not while off.
it('a run the card could not follow is not followed again while the assistant is off', async () => {
  const store = useAssistantStore()
  await store.loadStatus()                          // off
  const card = { id: 'm3', card: { action: 'run', agent: 'issue-digest', execution_id: 'exec-12345', title: 'Digest' }, state: 'lost', reason: 'r' }
  store.messages = [{ id: 'm2', role: 'assistant', content: '', cards: [card] }]
  calls.length = 0
  await store.recheckRun('m2', 'm3', { path: '/' })
  expect(store.messages[0].cards[0].state).toBe('lost')
  expect(calls).toEqual([])
})

describe("stale tab: a run or a credential switch whose poll is refused stops polling", () => {
  // A kept card the page follows again on load; the switch is set after this page read the status,
  // so the follower's first poll is refused with do_not_track (every assistant route but status is).
  it.each([
    ['run', { action: 'run', agent: 'issue-digest', execution_id: 'exec-12345', title: 'Digest' }, '/api/enterprise/assistant/runs/'],
    ['use-claude', { action: 'use-claude', kind: 'api_key', agents: ['issue-digest'] }, '/api/enterprise/assistant/credential/agents'],
  ])('%s', async (_, card, polled) => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    localStorage.setItem(KEEP_KEY, JSON.stringify({ at: Date.now(), conversationId: 'c1', since: null, messages: [
      { id: 'm1', role: 'user', content: 'go' },
      { id: 'm2', role: 'assistant', content: '', cards: [{ id: 'm3', card, state: 'making', progress: '', since: Date.now() }] },
    ] }))
    status = { ...ON_STATUS }
    const store = useAssistantStore()
    await store.loadStatus()
    status = { ...OFF_STATUS }
    await mountWidget()                             // restore() follows the kept card
    const reads = () => calls.filter((c) => c.url.startsWith(polled)).length
    await vi.advanceTimersByTimeAsync(5100)
    await flushPromises()
    expect(reads()).toBe(1)                         // one poll, refused
    expect(store.off).toEqual({ reason: 'do_not_track', message: OFF })
    expect(store.absent).toBe(false)
    await vi.advanceTimersByTimeAsync(60000)
    await flushPromises()
    expect(reads()).toBe(1)                         // and no more
    expect(posts()).toEqual([])
  })
})

it('feature off (an open-source build): the status answers 404 and the assistant is absent, as before', async () => {
  status = { missing: 404 }
  const store = useAssistantStore()
  await store.loadStatus()
  expect(store.absent).toBe(true)
  expect(store.off).toBeNull()
  expect(store.available).toBe(false)
})

describe('App: who holds the corner', () => {
  const mountApp = async () => {
    const auth = useAuthStore()
    auth.isAuthenticated = true
    auth.profileVerified = true
    auth.user = { username: 'admin', role: 'admin' }
    const enterprise = useEnterpriseStore()
    enterprise.featureFlagsLoaded = true
    enterprise.enterpriseFeatures = ['assistant']
    await useAssistantStore().loadStatus()
    wrapper = mount(App, { global: { stubs: {
      'router-view': true,
      AssistantWidget: { template: '<div data-testid="assistant-stub" />' },
      HelpChatWidget: { template: '<div data-testid="help-stub" />' },
    } } })
    await flushPromises()
  }

  it('an assistant that is off keeps the corner, so its panel can say why', async () => {
    await mountApp()
    expect(wrapper.find('[data-testid="assistant-stub"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="help-stub"]').exists()).toBe(false)
    expect(useAssistantStore().corner).toBe('assistant')
  })

  it('neither available nor off: the help widget keeps it, as before', async () => {
    status = { available: false }
    await mountApp()
    expect(wrapper.find('[data-testid="assistant-stub"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="help-stub"]').exists()).toBe(true)
    expect(useAssistantStore().corner).toBe('help')
  })
})
