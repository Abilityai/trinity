// @vitest-environment jsdom
/**
 * trinity-enterprise#1419 items 4 and 5 — the "Use this subscription on these
 * agents" card while the agents restart onto it, and after a reload.
 *
 * Seen on fresh sign-ups (2026-11-28): the switch restarts each agent in turn,
 * so the answer to `POST /credential/use` arrives after the page had stopped
 * waiting, and the card said "Not sure it all worked. Couldn't reach Trinity,
 * so it may not have been made." while the assistant a moment later said all
 * three were on Claude (item 4). A reload in that window brought the card back
 * with "Yes, switch them", and pressing it again was refused: "That didn't
 * work ... Nothing was changed." (item 5, also noted on ent#1415).
 *
 * Mounted (#2918) through the real AssistantWidget and the real store; the
 * instance answers through a mocked api. `useMode` is what happens to the
 * switch request: answered, answer lost after the switch was made, or still
 * open when the page reloads.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const ALLOWANCE = { plan: 'free', period_hours: 24, messages_left: 24, messages_limit: 25, builds_left: 0, builds_limit: 1, reached: null, resets_at: null }
const AGENTS = ['scout', 'chief', 'brain']
const calls = []
let turns
let off          // the agents not on the subscription (credential._report: not_using)
let moving       // bound, restart under way
let useMode      // 'ok' | 'lost' | 'hang' | 'fail' (a 500 that changed nothing)
let stuck        // the restarts never finish
let readsWhileMoving
let autonomy     // what /api/agents/scout/autonomy answers

vi.mock('@/api', () => {
  const respond = (method, url, body, config) => {
    calls.push({ method, url, body, params: config?.params, config })
    if (url === '/api/enterprise/assistant/status') {
      return { available: true, contacted: true, reachable: true, plan: 'free', email: null, allowance: null,
        trial_terms: { version: 't0', url: '', accepted: 't0' }, profile_known: true }
    }
    if (url === '/api/onboarding/first-run') return { first_run: false, seeded_agents: [], own_agent_count: 3 }
    if (url === '/api/enterprise/assistant/turn' || url === '/api/enterprise/assistant/turn/continue') {
      return turns.shift() || { status: 'final', conversation_id: 'c1', text: 'All three are on Claude.', cards: [], allowance: ALLOWANCE }
    }
    if (url === '/api/enterprise/assistant/credential' && method === 'get') {
      return { agent: null, name: config?.params?.name, set: true, current: 'subscription', use: '' }
    }
    if (url === '/api/enterprise/assistant/credential/agents') {
      const answer = { kind: config?.params?.kind, not_using: off.map((name) => ({ name, model_access: false })), moving: [...moving] }
      if (moving.length && !stuck && ++readsWhileMoving >= 2) moving = []     // the restarts finish
      return answer
    }
    if (url === '/api/enterprise/assistant/credential/use') {
      if (useMode === 'fail') throw { response: { status: 500, data: {} } }
      const extra = body.agents.filter((n) => !off.includes(n) && !moving.includes(n))
      if (extra.length) {
        throw { response: { status: 422, data: { detail: { code: 'not_listed', message: `Not among the agents off this Claude subscription: ${extra.join(', ')}. Nothing was changed.` } } } }
      }
      off = off.filter((n) => !body.agents.includes(n))
      if (useMode === 'ok') return { kind: body.kind, now_using: body.agents, not_switched: [] }
      moving = [...body.agents]
      if (useMode === 'lost') throw Object.assign(new Error('timeout of 30000ms exceeded'), { code: 'ECONNABORTED' })
      return 'hang'
    }
    if (url === '/api/agents') return [{ name: 'trinity-system', status: 'running', is_system: true }, ...AGENTS.map((name) => ({ name, status: 'running' }))]
    if (url === '/api/agents/autonomy-status') return {}
    if (url === '/api/agents/scout/autonomy' && method === 'get') return { autonomy_enabled: autonomy }
    if (url === '/api/agents/scout/autonomy' && method === 'put') { autonomy = body.enabled; return useMode === 'hang' ? 'hang' : {} }
    if (url === '/api/ops/schedules') return { schedules: [] }
    return {}
  }
  const answer = (data) => (data === 'hang' ? new Promise(() => {}) : { data })
  const client = {
    get: vi.fn(async (url, config) => answer(respond('get', url, undefined, config))),
    post: vi.fn(async (url, body, config) => answer(respond('post', url, body, config))),
    put: vi.fn(async (url, body) => answer(respond('put', url, body))),
    delete: vi.fn(async (url) => answer(respond('delete', url))),
  }
  return { default: client }
})
vi.mock('vue-router', () => ({ useRoute: () => ({ path: '/', params: {}, query: {} }), useRouter: () => ({ push: async () => {} }) }))
vi.mock('@/stores/agents', () => ({ useAgentsStore: () => ({ fetchAgents: async () => {} }) }))

import AssistantWidget from '@/components/assistant/AssistantWidget.vue'

const USE = '/api/enterprise/assistant/credential/use'
const TURN = '/api/enterprise/assistant/turn'
const final = (text, cards = []) => ({ status: 'final', conversation_id: 'c1', text, cards, allowance: ALLOWANCE })
const posted = (url) => calls.filter((c) => c.url === url && c.method === 'post')

describe('switching agents onto the subscription (ent#1419)', () => {
  let wrapper
  const useCard = () => wrapper.findAll('[data-testid="assistant-card"]').find((c) => c.text().includes('on these agents'))
  const button = (card, words) => card.findAll('button').find((b) => b.text() === words)
  const mountWidget = async () => {
    setActivePinia(createPinia())
    wrapper = mount(AssistantWidget, {
      attachTo: document.body,
      global: { stubs: {
        ChatBubble: { props: ['role', 'content'], template: '<div class="bubble" :data-role="role">{{ content }}</div>' },
        HelpChatWidget: { template: '<div />' },
      } },
    })
    await flushPromises()
    await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
    await flushPromises()
  }
  const offerSwitch = async () => {
    turns = [final('Shall I switch them?', [{ action: 'use-claude', kind: 'subscription', agents: AGENTS }])]
    await wrapper.get('[data-testid="assistant-input"]').setValue('put them on my subscription')
    await wrapper.get('[data-testid="assistant-input"]').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(button(useCard(), 'Yes, switch them')).toBeTruthy()
  }
  const pressYes = async () => {
    await button(useCard(), 'Yes, switch them').trigger('click')
    await flushPromises()
  }

  beforeEach(async () => {
    vi.useFakeTimers()
    calls.length = 0
    turns = []
    off = [...AGENTS]
    moving = []
    readsWhileMoving = 0
    stuck = false
    useMode = 'ok'
    autonomy = false
    localStorage.clear()
    sessionStorage.clear()
    await mountWidget()
  })
  afterEach(() => {
    wrapper.unmount()
    vi.useRealTimers()
  })

  it('the switch is given the time the restarts take, not the 30-second default', async () => {
    await offerSwitch()
    await pressYes()
    expect(posted(USE)).toHaveLength(1)
    expect(posted(USE)[0].config?.timeout).toBeGreaterThanOrEqual(240000)
  })

  it('while the agents restart the card shows progress, and nothing to press', async () => {
    useMode = 'hang'
    await offerSwitch()
    await pressYes()
    const card = useCard()
    expect(card.find('[data-testid="assistant-job"]').exists()).toBe(true)
    expect(card.text()).toMatch(/Switching 3 agents onto your subscription/)
    expect(card.text()).not.toContain('Needs your OK')
    expect(button(card, 'Yes, switch them')).toBeFalsy()
    expect(button(card, 'Not now')).toBeFalsy()
  })

  it('an answer lost after the switch was made: read back, said as done, never "may not have been made"', async () => {
    useMode = 'lost'
    await offerSwitch()
    await pressYes()
    await vi.runAllTimersAsync()
    await flushPromises()
    const card = useCard()
    expect(card.text()).not.toContain("Couldn't reach Trinity")
    expect(card.text()).not.toContain('Not sure it all worked')
    expect(card.text()).toContain('Done.')
    expect(card.text()).toContain('Now on it: scout, chief, brain.')
    expect(posted(TURN).at(-1).body.message).toBe('Done: Use this subscription on these agents: scout, chief, brain. Now on it: scout, chief, brain.')
  })

  it('a reload while it switches: the card is followed to done, never offered again, never sent twice', async () => {
    useMode = 'hang'
    await offerSwitch()
    await pressYes()
    wrapper.unmount()
    await mountWidget()          // the reload: the conversation comes back from this browser
    await vi.runAllTimersAsync()
    await flushPromises()
    const card = useCard()
    expect(button(card, 'Yes, switch them')).toBeFalsy()
    expect(card.text()).toContain('Done.')
    expect(card.text()).not.toContain("That didn't work")
    expect(posted(USE)).toHaveLength(1)
  })

  it('a reload after it was done keeps it done', async () => {
    await offerSwitch()
    await pressYes()
    expect(useCard().text()).toContain('Done.')
    wrapper.unmount()
    await mountWidget()
    expect(button(useCard(), 'Yes, switch them')).toBeFalsy()
    expect(useCard().text()).toContain('Done.')
  })

  it('a switch that changed nothing ends early with the plain failure, not five minutes of "Switching"', async () => {
    useMode = 'fail'
    await offerSwitch()
    await pressYes()
    await vi.advanceTimersByTimeAsync(45000)
    await flushPromises()
    const card = useCard()
    expect(card.text()).not.toMatch(/Switching 3 agents/)
    expect(card.text()).not.toContain('Not sure it all worked')
    expect(card.text()).toContain('None of them was switched.')
    expect(posted(TURN).at(-1).body.message).toMatch(/^That didn't work: Use this subscription on these agents/)
    expect(posted(USE)).toHaveLength(1)
  })

  it('a reload does not restart the five-minute wait', async () => {
    useMode = 'hang'
    stuck = true                  // the restarts never finish
    await offerSwitch()
    await pressYes()
    await vi.advanceTimersByTimeAsync(240000)
    wrapper.unmount()
    await mountWidget()          // four minutes in
    await vi.advanceTimersByTimeAsync(70000)
    await flushPromises()
    const card = useCard()
    expect(card.text()).not.toMatch(/Switching 3 agents|Restarting/)
    expect(card.text()).toContain('still restarting')
    expect(posted(USE)).toHaveLength(1)
  })

  describe('any change the page can read back (ent#1419 item 5)', () => {
    const autonomyCard = () => wrapper.findAll('[data-testid="assistant-card"]').find((c) => c.text().includes('Switch Autonomy on for scout'))
    const offerAutonomy = async () => {
      turns = [final('Shall I?', [{ action: 'autonomy-on', agent: 'scout' }])]
      await wrapper.get('[data-testid="assistant-input"]').setValue('let it run by itself')
      await wrapper.get('[data-testid="assistant-input"]').trigger('keydown', { key: 'Enter' })
      await flushPromises()
    }

    it('made before the reload: shown as done, nothing to press', async () => {
      useMode = 'hang'
      await offerAutonomy()
      await autonomyCard().findAll('button')[0].trigger('click')
      await flushPromises()
      wrapper.unmount()
      await mountWidget()
      await flushPromises()
      expect(autonomyCard().text()).toContain('Done.')
      expect(autonomyCard().findAll('button')).toHaveLength(0)
    })

    it('not made before the reload: asked again, as before', async () => {
      useMode = 'hang'
      await offerAutonomy()
      await autonomyCard().findAll('button')[0].trigger('click')
      await flushPromises()
      autonomy = false              // the request never reached the instance
      wrapper.unmount()
      await mountWidget()
      await flushPromises()
      expect(autonomyCard().findAll('button').map((b) => b.text())).toContain('Not now')
    })
  })
})
