// @vitest-environment jsdom
/**
 * trinity-enterprise#1409 — after the first result the assistant introduces
 * the team the instance came with in one card: Cornelius, the company brain
 * (set up with no command typed, then a document dropped on it), and the Chief
 * of Staff, corbin (ent#1416: a transcript or an email, and the person's name).
 * Never-an-example is ent#1416's (dashboardCoreAgents1416 / assistantChiefOnClaude1416).
 * Mounted through the real AssistantWidget and the real store; the instance
 * (`/api/onboarding/brain`, the task route, the execution read) is faked at
 * the api seam.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const ALLOWANCE = { plan: 'free', period_hours: 24, messages_left: 20, messages_limit: 25, builds_left: 0, builds_limit: 1, reached: null, resets_at: null }
const OWN = 'bakery-scout'
const BRAIN = 'cornelius'
const CHIEF = 'corbin'
const calls = []
let brain          // what /api/onboarding/brain answers (null → 500)
let brainAfterRun  // what it answers once the setup run ended
let runStatus
let seeded
let brainDelay   // ms before /api/onboarding/brain answers (0: at once)
let taskFails    // the task route refuses
let titles       // ent#1419: the labels the screens show (null: the seeded names)

vi.mock('@/api', () => {
  const respond = (method, url, body, config) => {
    calls.push({ method, url, body, params: config?.params, headers: config?.headers })
    if (url === '/api/enterprise/assistant/status') {
      return { available: true, contacted: true, reachable: true, plan: 'free', email: null, allowance: null, leads_setup: true,
        trial_terms: { version: 't0', url: '', accepted: 't0' }, profile_known: true }
    }
    if (url === '/api/onboarding/first-run') {
      return { first_run: false, seeded_agents: seeded, own_agent_count: 1, brain_agent: seeded.includes(BRAIN) ? BRAIN : null,
        core_agents: [CHIEF, BRAIN].filter((n) => seeded.includes(n)) }
    }
    if (url === '/api/onboarding/brain') {
      if (brain === null) throw Object.assign(new Error('down'), { response: { status: 500 } })
      return brain
    }
    if (url === '/api/enterprise/assistant/turn' || url === '/api/enterprise/assistant/turn/continue') {
      return { status: 'final', conversation_id: 'c1', text: 'Thanks.', cards: [], allowance: ALLOWANCE }
    }
    if (url === `/api/agents/${BRAIN}/task`) {
      if (taskFails) throw Object.assign(new Error('nope'), { response: { status: 503, data: { detail: 'Cornelius is stopped.' } } })
      return { execution_id: 'exec-brain-1', status: 'accepted' }
    }
    if (url === `/api/agents/${BRAIN}/executions/exec-brain-1`) {
      if (runStatus !== 'running') brain = brainAfterRun
      return { id: 'exec-brain-1', status: runStatus, error: runStatus === 'failed' ? 'Authentication failure: Not logged in' : null }
    }
    if (url === `/api/enterprise/assistant/runs/${OWN}/exec-own-1`) return { status: 'success', ended: true, ok: true }
    if (url === '/api/agents') {
      return [{ name: 'trinity-system', status: 'running', is_system: true }, { name: OWN, status: 'running' },
        ...seeded.map((name) => ({ name, status: 'running', ...((titles || {})[name] ? { display_label: titles[name] } : name === BRAIN ? { display_label: 'Cornelius' } : name === CHIEF ? { display_label: 'Corbin' } : {}) }))]
    }
    if (url === '/api/agents/autonomy-status') return {}
    return {}
  }
  const call = (method) => vi.fn(async (url, a, b) => {
    const config = method === 'get' || method === 'delete' ? a : b
    if (url === '/api/onboarding/brain' && brainDelay) await new Promise((r) => setTimeout(r, brainDelay))
    return { status: 200, data: respond(method, url, method === 'get' ? undefined : a, config) }
  })
  return { default: { get: call('get'), post: call('post'), put: call('put'), delete: call('delete') } }
})
vi.mock('vue-router', async () => {
  const { reactive } = await import('vue')
  const route = reactive({ path: '/', params: {}, query: {} })
  return { useRoute: () => route, useRouter: () => ({ push: async () => {} }), __route: route }
})
vi.mock('@/stores/agents', () => ({ useAgentsStore: () => ({ fetchAgents: async () => {} }) }))

import AssistantWidget from '@/components/assistant/AssistantWidget.vue'
import { useAssistantStore } from '@/stores/assistant'
import { useFirstRunStore } from '@/stores/firstRun'
import { BRAIN_OFFER_KEY, teamLabel } from '@/utils/companyBrain'
import { FIRST_RESULT_KEY } from '@/utils/firstSession'
import { __route as route } from 'vue-router'

const TURN = '/api/enterprise/assistant/turn'
const posted = (url) => calls.filter((c) => c.url === url && c.method === 'post')
const reads = () => calls.filter((c) => c.url === '/api/onboarding/brain').length
const keptCards = () => JSON.parse(localStorage.getItem('trinity-assistant-conversation') || '{"messages":[]}')
  .messages.flatMap((m) => m.cards || []).filter((c) => c.card?.action === 'brain')
const brainCards = (w) => w.findAll('[data-testid="assistant-card"]').filter((c) => c.text().includes('Already on your team'))

describe('the company brain (ent#1409)', () => {
  let wrapper
  let store

  // The person's first agent ran once and its result is in front of them.
  const firstResult = async () => {
    store.messages.push({ id: 'm-run', role: 'assistant', content: '', cards: [{
      id: 'c-run', card: { action: 'run', agent: OWN, execution_id: 'exec-own-1', title: 'its first task' },
      label: 'Running', note: '', state: 'making', reason: '', progress: '', picked: '', since: Date.now(), fraction: null,
    }] })
    const following = store.followRun('m-run', 'c-run', { path: '/' })
    await vi.runAllTimersAsync()
    await following
    await flushPromises()
  }
  const press = async (card, words) => {
    await card.findAll('button').find((b) => b.text() === words).trigger('click')
    await flushPromises()
  }

  beforeEach(async () => {
    vi.useFakeTimers()
    setActivePinia(createPinia())
    localStorage.clear()
    sessionStorage.clear()
    calls.length = 0
    seeded = ['acme-scout', CHIEF, BRAIN]
    brain = { agent: BRAIN, state: 'not_set_up', notes: 0 }
    brainAfterRun = { agent: BRAIN, state: 'ready', notes: 0 }
    runStatus = 'success'
    brainDelay = 0
    taskFails = false
    titles = null
    route.path = '/'
    wrapper = mount(AssistantWidget, { attachTo: document.body, global: { stubs: { HelpChatWidget: { template: '<div />' } } } })
    store = useAssistantStore()
    await useFirstRunStore().fetchState(true)
    await store.refreshFleet()
    await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
    await flushPromises()
  })
  afterEach(() => {
    wrapper.unmount()
    vi.useRealTimers()
  })

  describe('the assistant knows where the brain stands', () => {
    it('its own context line carries the state the instance gave', async () => {
      await store.send('hello', { path: '/' })
      expect(posted(TURN).at(-1).body.context.brain).toEqual({ agent: BRAIN, state: 'not_set_up', notes: 0 })
    })
    it('an unreadable brain is left out of the context, never guessed', async () => {
      brain = null
      await store.send('hello', { path: '/' })
      expect(posted(TURN).at(-1).body.context.brain).toBeUndefined()
    })
  })

  describe('the offer', () => {
    it('comes after the first result, never before it', async () => {
      expect(brainCards(wrapper)).toHaveLength(0)
      await firstResult()
      expect(localStorage.getItem(FIRST_RESULT_KEY)).toBeTruthy()
      const [card] = brainCards(wrapper)
      expect(card.text()).toContain('Already on your team: Corbin, your Chief of Staff; and Cornelius, your company brain')
      expect(card.text()).toContain('give it documents')
      expect(card.text()).toContain("you don't type anything")
      expect(card.text()).toContain('give it a meeting transcript or an email, tell it your name')
      expect(card.findAll('button').map((b) => b.text())).toEqual(['Set it up', 'Not now'])
    })

    // ent#1419: since #1416 the screens title the pair by role, and the card read
    // "Chief of Staff, your Chief of Staff; and Company Brain, your company brain".
    it('names each agent once when its title is its role (ent#1419)', async () => {
      titles = { [CHIEF]: 'Chief of Staff', [BRAIN]: 'Company Brain' }
      await store.refreshFleet()
      await firstResult()
      const [card] = brainCards(wrapper)
      expect(card.text()).toContain('Already on your team: your Chief of Staff and your Company Brain')
      expect(card.text()).not.toMatch(/Chief of Staff, your Chief of Staff|Company Brain, your company brain/i)
    })

    it('is not offered on a later result', async () => {
      localStorage.setItem(FIRST_RESULT_KEY, '1')
      await firstResult()
      expect(brainCards(wrapper)).toHaveLength(0)
    })

    it('declined once, it does not come back', async () => {
      await firstResult()
      await press(brainCards(wrapper)[0], 'Not now')
      expect(localStorage.getItem(BRAIN_OFFER_KEY)).toBe('declined')
      await store.offerBrain()
      await flushPromises()
      expect(brainCards(wrapper)).toHaveLength(1)
    })

    it('is not made when neither agent is there', async () => {
      seeded = ['acme-scout']
      await useFirstRunStore().fetchState(true)
      await store.refreshFleet()
      brain = { agent: null, state: 'absent', notes: null }
      await firstResult()
      expect(brainCards(wrapper)).toHaveLength(0)
    })

    it('a deleted brain leaves only the Chief of Staff on the card', async () => {
      seeded = ['acme-scout', CHIEF]
      await useFirstRunStore().fetchState(true)
      await store.refreshFleet()
      brain = { agent: null, state: 'absent', notes: null }
      await firstResult()
      const card = brainCards(wrapper)[0]
      expect(card.text()).toContain('Already on your team: Corbin, your Chief of Staff')
      expect(card.text()).not.toContain('Cornelius')
      await press(card, 'Show me how')
      expect(posted(`/api/agents/${BRAIN}/task`)).toHaveLength(0)
      const done = brainCards(wrapper)[0].text()
      expect(done).toContain('open Corbin in your Workspace, tell it your name, and drop a meeting transcript or an email')
      expect(done).not.toContain('Cornelius')
    })

    it('an instance without a Chief of Staff offers the brain alone', async () => {
      seeded = ['acme-scout', BRAIN]
      await useFirstRunStore().fetchState(true)
      await store.refreshFleet()
      await firstResult()
      const card = brainCards(wrapper)[0]
      expect(card.text()).toContain('Already on your team: Cornelius, your company brain')
      expect(card.text()).not.toContain('Chief of Staff')
    })

    it('says honestly when the brain cannot be read', async () => {
      brain = { agent: BRAIN, state: 'unknown', notes: null }
      await firstResult()
      expect(brainCards(wrapper)[0].text()).toContain("I can't reach it right now")
    })
  })

  describe('accepting it', () => {
    it('sets the brain up with no command typed, shows progress and says when it is ready', async () => {
      runStatus = 'running'
      await firstResult()
      const card = brainCards(wrapper)[0]
      await press(card, 'Set it up')
      expect(posted(`/api/agents/${BRAIN}/task`).map((c) => c.body)).toEqual([{ message: '/first-run --empty', async_mode: true }])
      await vi.advanceTimersByTimeAsync(5000)
      await flushPromises()
      expect(brainCards(wrapper)[0].find('[data-testid="assistant-job"]').text()).toContain('Setting up Cornelius')

      runStatus = 'success'
      await vi.runAllTimersAsync()
      await flushPromises()
      const done = brainCards(wrapper)[0].text()
      expect(done).toContain('Cornelius is ready, with no notes yet.')
      expect(done).toContain('Drop files to send to Cornelius')
      expect(done).toContain('take this in')
      expect(done).toContain('open Corbin in your Workspace, tell it your name, and drop a meeting transcript or an email')
      const told = posted(TURN).at(-1).body.message
      expect(told).toContain('The company brain Cornelius is ready with no notes yet.')
      expect(told).toContain('The Chief of Staff Corbin takes a meeting transcript or an email')
    })

    it('a brain already ready only shows the way in', async () => {
      brain = { agent: BRAIN, state: 'ready', notes: 12 }
      await firstResult()
      const card = brainCards(wrapper)[0]
      expect(card.text()).toContain('It is ready, with 12 notes.')
      await press(card, 'Show me how')
      expect(posted(`/api/agents/${BRAIN}/task`)).toHaveLength(0)
      expect(brainCards(wrapper)[0].text()).toContain('Cornelius is ready, with 12 notes.')
    })

    it('a setup that fails says why, in the agent’s own words', async () => {
      runStatus = 'failed'
      brainAfterRun = { agent: BRAIN, state: 'not_set_up', notes: 0 }
      await firstResult()
      await press(brainCards(wrapper)[0], 'Set it up')
      await vi.runAllTimersAsync()
      await flushPromises()
      const text = brainCards(wrapper)[0].text()
      expect(text).toContain("That didn't work.")
      expect(text).toContain('Not logged in')
    })
  })

  describe('the first message never waits on the brain (#4820 validation)', () => {
    it('a brain read slower than about 2 seconds is left out of the turn, and the turn goes', async () => {
      brainDelay = 60000
      const sending = store.send('hello', { path: '/' })
      await vi.advanceTimersByTimeAsync(2100)
      await sending
      const turn = posted(TURN).at(-1)
      expect(turn.body.message).toBe('hello')
      expect(turn.body.context.brain).toBeUndefined()
    })

    it('the read carries on in the background and the next turn has it, read once', async () => {
      brainDelay = 3000      // past the first turn's budget, inside the second's
      const first = store.send('hello', { path: '/' })
      await vi.advanceTimersByTimeAsync(2100)
      await first
      expect(posted(TURN).at(-1).body.context.brain).toBeUndefined()
      const second = store.send('and now?', { path: '/' })
      await vi.advanceTimersByTimeAsync(1500)
      await second
      expect(reads()).toBe(1)
      expect(posted(TURN).at(-1).body.context.brain).toEqual({ agent: BRAIN, state: 'not_set_up', notes: 0 })
    })
  })

  describe('the brain state is read again when it may have changed', () => {
    it('is not read on every turn', async () => {
      await store.send('hello', { path: '/' })
      await store.send('again', { path: '/' })
      expect(reads()).toBe(1)
    })

    it('is read again when the person comes back to the dashboard', async () => {
      await store.send('hello', { path: '/' })
      brain = { agent: BRAIN, state: 'ready', notes: 3 }
      route.path = '/agents/cornelius'
      await flushPromises()
      route.path = '/'
      await flushPromises()
      await store.send('back', { path: '/' })
      expect(posted(TURN).at(-1).body.context.brain).toEqual({ agent: BRAIN, state: 'ready', notes: 3 })
    })

    it('after a set-up run the next turn says it is ready', async () => {
      await store.send('hello', { path: '/' })
      await firstResult()
      await press(brainCards(wrapper)[0], 'Set it up')
      await vi.runAllTimersAsync()
      await flushPromises()
      await store.send('what now?', { path: '/' })
      expect(posted(TURN).at(-1).body.context.brain).toEqual({ agent: BRAIN, state: 'ready', notes: 0 })
    })
  })

  describe('one set-up run per card (#4820 validation)', () => {
    it('the task carries an Idempotency-Key that is the card’s own and survives a reload', async () => {
      runStatus = 'running'
      await firstResult()
      const key = keptCards()[0].card.key
      expect(key).toMatch(/^brain-setup-/)
      await press(brainCards(wrapper)[0], 'Set it up')
      expect(posted(`/api/agents/${BRAIN}/task`).map((c) => c.headers)).toEqual([{ 'Idempotency-Key': key }])
    })
  })

  // The widget saves on every store change while it is mounted; these endings
  // are the store's own to keep (as followBrain's are), so the save is checked
  // with the widget gone and the store answering the card directly.
  describe('an ending is kept, so a reload does not reopen the card (#4820 validation)', () => {
    const answer = async () => {
      const m = store.messages.find((x) => x.cards?.some((c) => c.card?.action === 'brain'))
      const c = m.cards.find((x) => x.card.action === 'brain')
      wrapper.unmount()
      wrapper = mount({ template: '<div />' })
      await store.answerCard(m.id, c.id, true, { path: '/' })
      await flushPromises()
    }
    it('done: the brain is gone and only the Chief of Staff is left', async () => {
      await firstResult()
      brain = { agent: null, state: 'absent', notes: null }
      await answer()
      expect(keptCards()[0].state).toBe('done')
    })

    it('refused: the brain is gone and nobody else is on the card', async () => {
      seeded = ['acme-scout', BRAIN]
      await useFirstRunStore().fetchState(true)
      await store.refreshFleet()
      await firstResult()
      brain = { agent: null, state: 'absent', notes: null }
      await answer()
      expect(keptCards()[0].state).toBe('refused')
    })

    it('refused: the run could not be started', async () => {
      taskFails = true
      await firstResult()
      await answer()
      expect(keptCards()[0].state).toBe('refused')
      expect(keptCards()[0].reason).toContain('Cornelius is stopped.')
    })

    it('done: a brain already ready', async () => {
      brain = { agent: BRAIN, state: 'ready', notes: 12 }
      await firstResult()
      await answer()
      expect(keptCards()[0].state).toBe('done')
    })
  })
})

describe('the offer card names a team, not one agent (ent#1409, ent#1416)', () => {
  it('a second core agent joins the same title with one more entry', () => {
    expect(teamLabel([{ name: 'Cornelius', role: 'company brain' }])).toBe('Already on your team: Cornelius, your company brain')
    expect(teamLabel([{ name: 'Corbin', role: 'Chief of Staff' }, { name: 'Cornelius', role: 'company brain' }]))
      .toBe('Already on your team: Corbin, your Chief of Staff; and Cornelius, your company brain')
    expect(teamLabel([])).toBe('')
  })
  it('a title that is the role is said once (ent#1419)', () => {
    expect(teamLabel([{ name: 'Chief of Staff', role: 'Chief of Staff' }, { name: 'Company Brain', role: 'company brain' }]))
      .toBe('Already on your team: your Chief of Staff and your Company Brain')
    expect(teamLabel([{ name: 'Corbin', role: 'Chief of Staff' }, { name: 'Company Brain', role: 'company brain' }]))
      .toBe('Already on your team: Corbin, your Chief of Staff; and your Company Brain')
  })
})
