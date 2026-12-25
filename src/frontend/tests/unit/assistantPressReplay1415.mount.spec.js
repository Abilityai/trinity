// @vitest-environment jsdom
/**
 * trinity-enterprise#1415 — one press is one turn. A choice pressed again after
 * its answer was lost gets the run that already happened, never a second run.
 *
 * Every step of a turn (the message, and each continue after it) goes under a
 * turn id of its own, and the instance holds each step's answer under that id
 * for a day (trinity-enterprise#1615). When a press's answer does not come back
 * and the press may have arrived, only the picked option can be pressed again,
 * and that sends the step whose answer was lost again: the same path, the same
 * body, the same id. The instance hands over what it already did. The offer
 * lasts as long as the instance holds that step.
 *
 * Mounted through the real AssistantWidget and the real store; each failure
 * carries the shape axios gives it.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const ALLOWANCE = { plan: 'free', period_hours: 24, messages_left: 20, messages_limit: 25, builds_left: 1, builds_limit: 1, reached: null, resets_at: null }
const DESIGN_ID = '11111111-2222-3333-4444-555555555555'
const calls = []
let turns
let confirm      // the answer to a confirmed tool: an object, a failure, or 'hang'
let build        // the answer to a Build

const failure = (props) => Object.assign(new Error('failed'), { isAxiosError: true }, props)
const NO_RESPONSE = () => failure({ code: 'ERR_NETWORK' })
const TIMEOUT = () => failure({ code: 'ECONNABORTED' })
const BAD_GATEWAY = () => failure({ response: { status: 502, data: '<html>502 Bad Gateway</html>' } })
const GATEWAY_TIMEOUT = () => failure({ response: { status: 504, data: '<html>504 Gateway Time-out</html>' } })
const RUNNING = () => failure({ response: { status: 409, data: { detail: { code: 'turn_running', message: 'Trinity is still answering that message.' } } } })
const CODED_502 = () => failure({ response: { status: 502, data: { detail: { code: 'gateway_interrupted', message: "Trinity didn't finish answering." } } } })
const SERVER_ERROR = () => failure({ response: { status: 500, data: 'Internal Server Error' } })
const NAMED_403 = () => failure({ response: { status: 403, data: { detail: { code: 'not_allowed', message: 'Not for you.' } } } })
const OUTCOME_UNKNOWN = () => failure({ response: { status: 409, data: { detail: { code: 'turn_outcome_unknown', message: 'Trinity stopped before it finished answering this, so some of it may already have run.' } } } })
const BUILD_RUNNING = () => failure({ response: { status: 409, data: { detail: { code: 'build_running', message: 'That design is still being built.' } } } })

vi.mock('@/api', () => {
  const respond = (method, url, body) => {
    calls.push({ method, url, body })
    if (url === '/api/enterprise/assistant/status') {
      return { available: true, contacted: true, reachable: true, plan: 'free', email: null, allowance: null, leads_setup: true,
        trial_terms: { version: 't0', url: '', accepted: 't0' }, profile_known: true }
    }
    if (url === '/api/onboarding/first-run') return { first_run: false, seeded_agents: [], own_agent_count: 1 }
    if (url === '/api/enterprise/assistant/turn' || url === '/api/enterprise/assistant/turn/continue') {
      return turns.shift() || { status: 'final', conversation_id: 'c1', text: 'Thanks.', cards: [], allowance: ALLOWANCE }
    }
    if (url === '/api/enterprise/assistant/tools/confirm') return confirm
    if (url === `/api/enterprise/assistant/designs/${DESIGN_ID}/build`) return build
    if (url === '/api/agents') return [{ name: 'mine', status: 'running' }]
    if (url === '/api/agents/autonomy-status') return {}
    if (url === '/api/ops/schedules') return { schedules: [] }
    return {}
  }
  const answer = (data) => {
    if (typeof data === 'function') throw data()
    if (data === 'hang') return new Promise(() => {})
    return { data }
  }
  const client = {
    get: vi.fn(async (url) => answer(respond('get', url))),
    post: vi.fn(async (url, body) => answer(respond('post', url, body))),
    put: vi.fn(async (url, body) => answer(respond('put', url, body))),
    delete: vi.fn(async (url) => answer(respond('delete', url))),
  }
  return { default: client }
})
vi.mock('vue-router', () => ({ useRoute: () => ({ path: '/', params: {}, query: {} }), useRouter: () => ({ push: async () => {} }) }))
vi.mock('@/stores/agents', () => ({ useAgentsStore: () => ({ fetchAgents: async () => {} }) }))

import AssistantWidget from '@/components/assistant/AssistantWidget.vue'
import { useAssistantStore } from '@/stores/assistant'

const TURN = '/api/enterprise/assistant/turn'
const CONTINUE = '/api/enterprise/assistant/turn/continue'
const OPTIONS = ['Inbox helper', 'Research scout', 'Weekly writer']
const LOST = 'Trinity may already have your choice. Press it again to get its answer.'
const TOO_LATE = 'Too long has passed to press that choice again safely. Ask what happened before choosing again.'
const RELOADED = 'The page reloaded before this answered, so it may have run. Check before doing it again.'
// As long as the instance holds a step's answer (held.HELD_SECONDS), counted from the step's start.
const WINDOW_MS = 24 * 3600 * 1000
// How long the panel follows a step still running (trinity-enterprise#1615).
const FOLLOW_MS = 50 * 60000
const final = (text, cards = []) => ({ status: 'final', conversation_id: 'c1', text, cards, allowance: ALLOWANCE })
const working = () => ({ status: 'working', conversation_id: 'c1', activity: ['Reading'], text: '', cards: [] })
const CHOICE = { action: 'choice', question: 'Which one first?', options: OPTIONS }
const posts = (url) => calls.filter((c) => c.url === url && c.method === 'post').map((c) => c.body)

describe('one press is one turn (ent#1415)', () => {
  let wrapper
  const open = async () => {
    setActivePinia(createPinia())
    wrapper = mount(AssistantWidget, { attachTo: document.body, global: { stubs: { HelpChatWidget: { template: '<div />' } } } })
    await flushPromises()
    await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
    await flushPromises()
  }
  const reload = async () => {
    wrapper.unmount()
    await open()
  }
  const say = async (text) => {
    await wrapper.get('[data-testid="assistant-input"]').setValue(text)
    await wrapper.get('[data-testid="assistant-input"]').trigger('keydown', { key: 'Enter' })
    await flushPromises()
  }
  const offer = async (cards = [CHOICE]) => {
    turns = [final('Here are three.', cards)]
    await say('what should I build?')
  }
  const choiceButtons = (i = 0) => wrapper.findAll('[data-testid="assistant-choice"]')[i].findAll('button')
  const press = async (label, i = 0) => {
    await choiceButtons(i).find((b) => b.text() === label).trigger('click')
    await flushPromises()
  }
  const enabled = (i = 0) => choiceButtons(i).filter((b) => b.attributes('disabled') === undefined).map((b) => b.text())
  const said = () => useAssistantStore().messages.filter((m) => m.role === 'user').map((m) => m.content)

  beforeEach(async () => {
    vi.useFakeTimers()
    localStorage.clear()
    sessionStorage.clear()
    calls.length = 0
    turns = []
    confirm = { ok: true, content: 'Done.' }
    build = { design_id: DESIGN_ID, agents: [] }
    await open()
  })
  afterEach(() => {
    wrapper.unmount()
    vi.useRealTimers()
  })

  describe('a press whose answer did not come back may be pressed again, as the same press', () => {
    it('a proxy error (bare 502): the picked option only, and the re-press is the first press again', async () => {
      await offer()
      turns = [BAD_GATEWAY]
      await press('Research scout')
      expect(enabled()).toEqual(['Research scout'])
      expect(wrapper.text()).toContain(LOST)

      turns = [final('Building it.')]
      await press('Research scout')
      const [first, again] = posts(TURN).slice(-2)
      expect(again.turn_id).toBe(first.turn_id)
      expect(again.message).toBe(first.message)
      expect(again.conversation_id).toBe(first.conversation_id)
      expect(wrapper.text()).toContain('Building it.')
      expect(enabled()).toEqual([])
      expect(wrapper.text()).not.toContain(LOST)
    })

    it('no response, after the automatic re-sends: the re-press carries the same id', async () => {
      await offer()
      turns = [NO_RESPONSE, NO_RESPONSE, NO_RESPONSE, NO_RESPONSE, NO_RESPONSE, NO_RESPONSE]
      await press('Research scout')
      await vi.advanceTimersByTimeAsync(31000)
      await flushPromises()
      expect(enabled()).toEqual(['Research scout'])

      turns = [final('Here it is.')]
      await press('Research scout')
      const ids = new Set(posts(TURN).slice(1).map((b) => b.turn_id))
      expect(posts(TURN).slice(1)).toHaveLength(7)
      expect(ids.size).toBe(1)
    })

    it.each([
      ['timed out in the browser', TIMEOUT],
      ['timed out at the proxy (504)', GATEWAY_TIMEOUT],
    ])('%s: the picked option is usable again, the others are not', async (_, lost) => {
      await offer()
      turns = [lost]
      await press('Research scout')
      expect(enabled()).toEqual(['Research scout'])
      expect(wrapper.text()).toContain(LOST)
    })

    it('still running when the panel stopped following it (409 turn_running): the same', async () => {
      await offer()
      turns = Array.from({ length: 1100 }, () => RUNNING)
      await press('Research scout')
      await vi.advanceTimersByTimeAsync(FOLLOW_MS + 60000)
      await flushPromises()
      expect(enabled()).toEqual(['Research scout'])
      turns = [final('It was done.')]
      await press('Research scout')
      expect(new Set(posts(TURN).slice(1).map((b) => b.turn_id)).size).toBe(1)
      expect(wrapper.text()).toContain('It was done.')
    })

    it('lost on a continue: the re-press sends that continue again under its own id, never the message again, and goes on from its answer', async () => {
      await offer()
      turns = [working(), BAD_GATEWAY]
      await press('Research scout')
      expect(enabled()).toEqual(['Research scout'])
      expect(posts(TURN)).toHaveLength(2)
      const lost = posts(CONTINUE).at(-1)

      turns = [working(), final('All done.')]
      await press('Research scout')
      expect(posts(TURN)).toHaveLength(2)                     // the message is not sent again
      expect(posts(CONTINUE)).toHaveLength(3)
      expect(posts(CONTINUE)[1]).toEqual(lost)                // the lost step, as it was
      expect(posts(CONTINUE)[2].turn_id).not.toBe(lost.turn_id)   // the next step has an id of its own
      expect(wrapper.text()).toContain('All done.')
      expect(enabled()).toEqual([])
    })

    it('several questions: the re-press sends exactly the message the press sent', async () => {
      await offer([CHOICE, { action: 'choice', question: 'How often?', options: ['Daily', 'Weekly'] }])
      await press('Research scout', 0)
      turns = [BAD_GATEWAY]
      await press('Weekly', 1)
      expect(enabled(0)).toEqual(['Research scout'])
      expect(enabled(1)).toEqual(['Weekly'])

      turns = [final('Both noted.')]
      await press('Weekly', 1)
      const [first, again] = posts(TURN).slice(-2)
      expect(first.message).toBe('Which one first? Research scout\nHow often? Weekly')
      expect(again).toMatchObject({ turn_id: first.turn_id, message: first.message })
    })

    it('an answer clicked earlier that went along with the press goes along with the re-press too', async () => {
      const ask = { action: 'choice', question: 'Name it?', options: ['Scout', 'Finder'] }
      await offer([ask, { action: 'choice', question: 'Where?', options: ['Here', 'There'] }, { action: 'tool', tool: 'start_agent', args: { name: 'mine' } }])
      await press('Scout', 0)                     // the second question is still open
      turns = [final('Started. One more.', [CHOICE])]
      const tool = wrapper.findAll('[data-testid="assistant-card"]').at(-1)
      await tool.findAll('button').find((b) => !['Not now', 'Details'].includes(b.text())).trigger('click')
      await flushPromises()
      turns = [BAD_GATEWAY]
      await press('Research scout', 2)
      const first = posts(TURN).at(-1)
      expect(first.message).toBe('Name it? Scout\nResearch scout')

      turns = [final('Noted.')]
      await press('Research scout', 2)
      expect(posts(TURN).at(-1)).toMatchObject({ turn_id: first.turn_id, message: first.message })
    })
  })

  describe('reloads and the window', () => {
    it('a reload while the press was being answered: the step is asked for again by its id, and a lost answer there leaves the press to repeat', async () => {
      await offer()
      turns = ['hang']
      await press('Research scout')
      const id = posts(TURN).at(-1).turn_id
      turns = [BAD_GATEWAY]
      await reload()
      expect(posts(TURN).at(-1).turn_id).toBe(id)             // picked up on the reload (ent#1615)
      expect(enabled()).toEqual(['Research scout'])
      expect(wrapper.text()).toContain(LOST)
      turns = [final('Here it is.')]
      await press('Research scout')
      expect(posts(TURN).at(-1).turn_id).toBe(id)
      expect(said().filter((m) => m === 'Research scout')).toHaveLength(1)
      expect(wrapper.text()).toContain('Here it is.')
      await reload()
      expect(enabled()).toEqual([])
    })

    it('a reload while the press was being answered, answered on the reload: settled, never offered again', async () => {
      await offer()
      turns = ['hang']
      await press('Research scout')
      turns = [final('Here it is.')]
      await reload()
      expect(wrapper.text()).toContain('Here it is.')
      expect(enabled()).toEqual([])
      const sent = posts(TURN).length
      await reload()
      expect(enabled()).toEqual([])
      expect(posts(TURN)).toHaveLength(sent)
    })

    it('a reload after the answer was lost, inside the window: still the same press, shown once', async () => {
      await offer()
      turns = [BAD_GATEWAY]
      await press('Weekly writer')
      const id = posts(TURN).at(-1).turn_id
      await reload()
      expect(enabled()).toEqual(['Weekly writer'])
      turns = [final('On it.')]
      await press('Weekly writer')
      expect(posts(TURN).at(-1).turn_id).toBe(id)
      expect(said().filter((m) => m === 'Weekly writer')).toHaveLength(1)
      expect(enabled()).toEqual([])
    })

    it('a reload once the window has passed: closed, said so, nothing sent', async () => {
      await offer()
      turns = [BAD_GATEWAY]
      await press('Research scout')
      const sent = posts(TURN).length
      vi.setSystemTime(Date.now() + WINDOW_MS / 2)
      useAssistantStore().keep()                         // something else in the conversation was kept later on
      wrapper.unmount()
      vi.setSystemTime(Date.now() + WINDOW_MS / 2 + 60000)
      await open()
      expect(enabled()).toEqual([])
      expect(wrapper.text()).toContain(TOO_LATE)
      expect(posts(TURN)).toHaveLength(sent)
    })

    it.each([
      ["Trinity's own coded 502", CODED_502],
      ['a plain 500', SERVER_ERROR],
      ['a named refusal (403)', NAMED_403],
      ['a refusal held for a step that stopped after Trinity answered it (409 turn_outcome_unknown)', OUTCOME_UNKNOWN],
    ])('a press Trinity answered with %s stays closed, also after a reload inside the window', async (_, refusal) => {
      await offer()
      turns = [refusal]
      await press('Research scout')
      expect(enabled()).toEqual([])
      const sent = posts(TURN).length
      await reload()
      expect(enabled()).toEqual([])
      expect(posts(TURN)).toHaveLength(sent)
    })

    it('a press that was answered stays closed after a reload', async () => {
      await offer()
      turns = [final('Done it.')]
      await press('Research scout')
      await reload()
      expect(enabled()).toEqual([])
    })

    it('a press pressed again after its window, when the window timer never fired, sends nothing and closes', async () => {
      await offer()
      turns = [BAD_GATEWAY]
      await press('Research scout')
      const sent = posts(TURN).length
      vi.setSystemTime(Date.now() + WINDOW_MS + 1000)     // the clock moved on without the timer running (a throttled tab)
      await press('Research scout')
      expect(posts(TURN)).toHaveLength(sent)
      expect(enabled()).toEqual([])
      expect(wrapper.text()).toContain(TOO_LATE)
    })

    it('a re-press told the turn is still running stops polling when the window ends', async () => {
      await offer()
      turns = [BAD_GATEWAY]
      await press('Research scout')
      vi.setSystemTime(Date.now() + WINDOW_MS - 10000)
      const before = posts(TURN).length
      turns = Array.from({ length: 200 }, () => RUNNING)
      await press('Research scout')
      await vi.advanceTimersByTimeAsync(300000)
      await flushPromises()
      expect(posts(TURN).length - before).toBeLessThanOrEqual(5)   // 10 s of 3 s polls, not the 50 minutes a step is followed
      expect(enabled()).toEqual([])
    })

    it('a lost press left alone closes when its window ends', async () => {
      await offer()
      turns = [TIMEOUT]
      await press('Research scout')
      await vi.advanceTimersByTimeAsync(WINDOW_MS - 1000)
      expect(enabled()).toEqual(['Research scout'])
      await vi.advanceTimersByTimeAsync(2000)
      await flushPromises()
      expect(enabled()).toEqual([])
      expect(wrapper.text()).toContain(TOO_LATE)
    })

    it('the automatic re-sends of a re-press stop when the window ends', async () => {
      await offer()
      turns = [BAD_GATEWAY]
      await press('Research scout')
      vi.setSystemTime(Date.now() + WINDOW_MS - 2000)
      const before = posts(TURN).length
      turns = Array.from({ length: 10 }, () => NO_RESPONSE)
      await press('Research scout')
      await vi.advanceTimersByTimeAsync(40000)
      await flushPromises()
      expect(posts(TURN).length - before).toBe(2)     // the press, and the one re-send that fits before the end
    })
  })

  describe('only the recorded press', () => {
    it('another option of a lost press is refused by the store itself', async () => {
      await offer()
      turns = [BAD_GATEWAY]
      await press('Research scout')
      const store = useAssistantStore()
      const m = store.messages.find((x) => x.cards?.some((c) => c.card.action === 'choice'))
      const before = posts(TURN).length
      await store.answerChoice(m.id, m.cards[0].id, 'Inbox helper', { path: '/' })
      await flushPromises()
      expect(posts(TURN)).toHaveLength(before)
      expect(enabled()).toEqual(['Research scout'])
    })

    it('a fault in this page before the press was sent: nothing went, so the answers stand as clicked and one click sends them', async () => {
      await offer()
      const store = useAssistantStore()
      const before = posts(TURN).length
      vi.spyOn(store, 'refreshFleet').mockRejectedValueOnce(new TypeError('broken'))   // the page fails before it sends
      await press('Research scout')
      expect(posts(TURN)).toHaveLength(before)
      expect(enabled()).toEqual(OPTIONS)
      expect(wrapper.text()).not.toContain(LOST)
      turns = [final('Noted.')]
      await press('Research scout')
      expect(posts(TURN)).toHaveLength(before + 1)
      expect(said().filter((x) => x === 'Research scout')).toHaveLength(1)
    })

    it('writing instead closes a lost press and leaves it out of what is sent', async () => {
      await offer()
      turns = [BAD_GATEWAY]
      await press('Research scout')
      turns = [final('Fine.')]
      await say('actually, something else')
      expect(posts(TURN).at(-1).message).toBe('actually, something else')
      expect(enabled()).toEqual([])
    })

    it('a typed message whose answer was lost and is typed again instead of sent again is a new message, and its offer closes (ent#1528)', async () => {
      turns = [TIMEOUT]
      await say('hello there')
      expect(wrapper.find('[data-testid="assistant-send-again"]').exists()).toBe(true)
      turns = [final('Hi.')]
      await say('hello there')
      const [first, again] = posts(TURN).slice(-2)
      expect(again.turn_id).not.toBe(first.turn_id)
      expect(wrapper.find('[data-testid="assistant-send-again"]').exists()).toBe(false)
    })
  })

  describe('cards', () => {
    const designCard = {
      action: 'build', design_id: DESIGN_ID,
      design: { title: 'Agency', summary: 'Three agents.', to_do_after: [],
        agents: [{ name: 'agency-front', job: 'work', credentials: [], schedule: null, calls: [] }] },
    }
    const card = (words) => wrapper.findAll('[data-testid="assistant-card"]').find((c) => c.text().includes(words))

    it('a Build answered that the design is still being built: followed as Building, Build not offered', async () => {
      turns = [final('Here is the design.', [designCard])]
      await say('build me the agency team')
      build = BUILD_RUNNING
      await card('Agency').findAll('button').find((b) => b.text() === 'Build').trigger('click')
      await flushPromises()
      const c = card('Agency')
      expect(c.findAll('button').find((b) => b.text() === 'Build')).toBeFalsy()
      expect(c.text()).toContain('Building')
      expect(c.text()).not.toContain('refused')
      await vi.advanceTimersByTimeAsync(6000)
      expect(calls.filter((x) => x.url === '/api/agents').length).toBeGreaterThan(1)
    })

    it('a confirmed change whose answer a reload interrupted is closed as may have run, never offered again', async () => {
      turns = [final('Shall I?', [{ action: 'tool', tool: 'start_agent', args: { name: 'mine' } }])]
      await say('start mine')
      confirm = 'hang'
      await card('mine').findAll('button').find((b) => !['Not now', 'Details'].includes(b.text())).trigger('click')
      await flushPromises()
      await reload()
      const c = card('mine')
      expect(c.findAll('button').map((b) => b.text())).toEqual(['Details'])
      expect(c.text()).toContain(RELOADED)
      expect(calls.filter((x) => x.url === '/api/enterprise/assistant/tools/confirm')).toHaveLength(1)
    })
  })
})
