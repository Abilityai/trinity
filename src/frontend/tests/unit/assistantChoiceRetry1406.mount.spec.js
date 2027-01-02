// @vitest-environment jsdom
/**
 * trinity-enterprise#1406 — a choice that never reached the assistant can be
 * pressed again. Mounted through the real AssistantWidget and the real store.
 *
 * Seen on the sign-up walk of 2026-11-27 (dev, build a864be8): the three
 * proposed-agent buttons were pressed, the network dropped, "Couldn't reach the
 * assistant" showed, and every button stayed disabled, also after a reload.
 * Only typing the button's text went on.
 *
 * trinity-enterprise#1415: a press whose answer did not come back may have run
 * (ent#1463), so only the option that was pressed comes back, and pressing it
 * again sends the step whose answer was lost again (same path, same body, same
 * turn id): the instance hands over what it already did instead of running it twice.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const ALLOWANCE = { plan: 'free', period_hours: 24, messages_left: 20, messages_limit: 25, builds_left: 0, builds_limit: 1, reached: null, resets_at: null }
const calls = []
let turns

const failure = (props) => Object.assign(new Error('failed'), props)
const NETWORK = () => failure({ code: 'ERR_NETWORK' })
const TIMEOUT = () => failure({ code: 'ECONNABORTED' })
const BAD_GATEWAY = () => failure({ response: { status: 502, data: '<html>502 Bad Gateway</html>' } })
const INTERRUPTED = () => failure({ response: { status: 502, data: { detail: { code: 'gateway_interrupted', message: "Trinity didn't finish answering. Send that again." } } } })
const SERVER_ERROR = () => failure({ response: { status: 500, data: { detail: 'Internal Server Error' } } })

vi.mock('@/api', () => {
  const respond = (method, url, body) => {
    calls.push({ method, url, body })
    if (url === '/api/enterprise/assistant/status') {
      return { available: true, contacted: true, reachable: true, plan: 'free', email: null, allowance: null, leads_setup: true,
        trial_terms: { version: 't0', url: '', accepted: 't0' }, profile_known: true }
    }
    if (url === '/api/onboarding/first-run') return { first_run: false, seeded_agents: [], own_agent_count: 1 }
    if (url === '/api/enterprise/assistant/turn' || url === '/api/enterprise/assistant/turn/continue') {
      const next = turns.shift() || { status: 'final', conversation_id: 'c1', text: 'Thanks.', cards: [], allowance: ALLOWANCE }
      if (typeof next === 'function') throw next()
      return next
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

const TURN = '/api/enterprise/assistant/turn'
const OPTIONS = ['Inbox helper', 'Research scout', 'Weekly writer']
const final = (text, cards = []) => ({ status: 'final', conversation_id: 'c1', text, cards, allowance: ALLOWANCE })
const CHOICE = { action: 'choice', question: 'Which one first?', options: OPTIONS }
const sentTurns = () => calls.filter((c) => c.url === TURN && c.method === 'post').map((c) => c.body.message)
const turnIds = () => calls.filter((c) => c.url === TURN && c.method === 'post').map((c) => c.body.turn_id)
const LOST = 'Trinity may already have your choice. Press it again to get its answer.'

describe('a choice that failed to send can be pressed again (ent#1406)', () => {
  let wrapper

  const open = () => mount(AssistantWidget, {
    attachTo: document.body,
    global: { stubs: { HelpChatWidget: { template: '<div />' } } },
  })
  const offerChoice = async () => {
    turns = [final('Here are three.', [CHOICE])]
    await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="assistant-input"]').setValue('what should I build?')
    await wrapper.get('[data-testid="assistant-input"]').trigger('keydown', { key: 'Enter' })
    await flushPromises()
  }
  const buttons = () => wrapper.get('[data-testid="assistant-choice"]').findAll('button')
  const press = async (label) => {
    await buttons().find((b) => b.text() === label).trigger('click')
    await flushPromises()
  }
  const enabled = () => buttons().filter((b) => b.attributes('disabled') === undefined).map((b) => b.text())
  const reload = async () => {
    wrapper.unmount()
    setActivePinia(createPinia())
    wrapper = open()
    await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
    await flushPromises()
  }

  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
    sessionStorage.clear()
    calls.length = 0
    turns = []
    wrapper = open()
  })
  afterEach(() => wrapper.unmount())

  it('the network drops: the picked option is usable again, and one click sends the same press', async () => {
    await offerChoice()
    turns = [NETWORK]
    await press('Research scout')

    expect(enabled()).toEqual(['Research scout'])
    expect(wrapper.text()).toContain(LOST)

    turns = [final('Building it.')]
    await press('Research scout')
    expect(sentTurns().slice(-2)).toEqual(['Research scout', 'Research scout'])
    const [first, again] = turnIds().slice(-2)
    expect(again).toBe(first)
    expect(wrapper.text()).toContain('Building it.')
    expect(enabled()).toEqual([])                      // now it was answered: it cannot go twice
    expect(wrapper.text()).not.toContain(LOST)
  })

  it('the choice that failed is not left showing as said', async () => {
    await offerChoice()
    turns = [NETWORK]
    await press('Research scout')
    const store = (await import('@/stores/assistant')).useAssistantStore()
    expect(store.messages.filter((m) => m.role === 'user').map((m) => m.content)).toEqual(['what should I build?'])
  })

  it('a proxy error with no words of Trinity\'s own (502) is the same: the picked option only', async () => {
    await offerChoice()
    turns = [BAD_GATEWAY]
    await press('Inbox helper')
    expect(enabled()).toEqual(['Inbox helper'])
  })

  it("Trinity's own 502 (gateway_interrupted) may have taken the turn: closed, with Trinity's words", async () => {
    await offerChoice()
    turns = [INTERRUPTED]
    await press('Inbox helper')
    expect(enabled()).toEqual([])
    expect(wrapper.text()).toContain("Trinity didn't finish answering")
    expect(wrapper.text()).not.toContain(LOST)
  })

  it('a 500 is an answer from Trinity: the choice stays closed', async () => {
    await offerChoice()
    turns = [SERVER_ERROR]
    await press('Inbox helper')
    expect(enabled()).toEqual([])
    expect(wrapper.text()).not.toContain(LOST)
  })

  it('after a reload the picked option is still usable, and one click sends the same press', async () => {
    await offerChoice()
    turns = [NETWORK]
    await press('Weekly writer')
    const first = turnIds().at(-1)
    await reload()

    expect(enabled()).toEqual(['Weekly writer'])
    turns = [final('On it.')]
    await press('Weekly writer')
    expect(sentTurns().at(-1)).toBe('Weekly writer')
    expect(turnIds().at(-1)).toBe(first)
    expect(enabled()).toEqual([])
  })

  it('a choice whose answer timed out can be pressed again, as the same press, also after a reload', async () => {
    await offerChoice()
    turns = [TIMEOUT]
    await press('Research scout')
    expect(enabled()).toEqual(['Research scout'])
    const first = turnIds().at(-1)
    await reload()
    expect(enabled()).toEqual(['Research scout'])
    turns = [final('It had run: here is what it did.')]
    await press('Research scout')
    expect(turnIds().at(-1)).toBe(first)
    expect(wrapper.text()).toContain('It had run')
  })

  it('a choice that failed mid-turn is pressed again as the step that was lost, under its id', async () => {
    await offerChoice()
    turns = [{ status: 'working', conversation_id: 'c1', activity: ['Reading'] }, NETWORK]
    await press('Research scout')
    expect(enabled()).toEqual(['Research scout'])
    const continues = () => calls.filter((c) => c.url === `${TURN}/continue` && c.method === 'post').map((c) => c.body)
    const lost = continues().at(-1)
    const sent = sentTurns().length
    turns = [final('Done.')]
    await press('Research scout')
    expect(sentTurns()).toHaveLength(sent)              // the message itself is not sent again
    expect(continues().slice(-2)).toEqual([lost, lost])
    expect(wrapper.text()).toContain('Done.')
  })
})
