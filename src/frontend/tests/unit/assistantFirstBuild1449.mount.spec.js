// @vitest-environment jsdom
/**
 * trinity-enterprise#1449 — rough edges from the first real build of a system
 * template on a dev instance (2026-12-01, the `agency` template).
 *
 * Item 1: after the seven agents were built, a reload showed the design card
 * with a live Build button and "Not now" again, and no result. The build's
 * answer had not arrived when the page reloaded, and a card whose answer the
 * reload lost was simply offered again. Pressing Build a second time creates
 * nothing: the platform would make every agent under another name, so the
 * build is refused and the card reads as a failure.
 *
 * Item 4: switching nine agents onto the subscription took about three
 * minutes, with no progress shown in the card until the end.
 *
 * Mounted (#2918) through the real AssistantWidget and the real store; the
 * instance answers through a mocked api.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const ALLOWANCE = { plan: 'free', period_hours: 24, messages_left: 24, messages_limit: 25, builds_left: 1, builds_limit: 1, reached: null, resets_at: null }
const DESIGN_ID = '11111111-2222-3333-4444-555555555555'
const DESIGN = ['agency-front', 'agency-research', 'agency-writer']
const calls = []
let turns
let present      // the agents this instance has
let buildMode    // 'ok' | 'hang' (the answer never comes back to this page)
let off          // agents not on the subscription
let moving       // agents restarting onto it
let useMode      // 'ok' | 'hang'

vi.mock('@/api', () => {
  const respond = (method, url, body, config) => {
    calls.push({ method, url, body, params: config?.params, config })
    if (url === '/api/enterprise/assistant/status') {
      return { available: true, contacted: true, reachable: true, plan: 'free', email: null, allowance: null,
        trial_terms: { version: 't0', url: '', accepted: 't0' }, profile_known: true }
    }
    if (url === '/api/onboarding/first-run') return { first_run: false, seeded_agents: [], own_agent_count: 3 }
    if (url === '/api/enterprise/assistant/turn' || url === '/api/enterprise/assistant/turn/continue') {
      return turns.shift() || { status: 'final', conversation_id: 'c1', text: 'Noted.', cards: [], allowance: ALLOWANCE }
    }
    if (url === `/api/enterprise/assistant/designs/${DESIGN_ID}/build`) {
      present = [...present, ...DESIGN.filter((n) => !present.includes(n))]
      if (buildMode === 'hang') return 'hang'
      return { design_id: DESIGN_ID, title: 'Agency', built: 3, asked: 3,
        agents: DESIGN.map((name) => ({ name, created: true, files: 4, schedule: null, problem: '' })) }
    }
    if (url === '/api/enterprise/assistant/credential/agents') {
      const answer = { kind: config?.params?.kind, not_using: off.map((name) => ({ name, model_access: false })), moving: [...moving] }
      // The switch goes one agent at a time: each read sees one more on it.
      if (useMode === 'hang') {
        if (moving.length) moving = moving.slice(1)
        else if (off.length) moving = [off.shift()]
      }
      return answer
    }
    if (url === '/api/enterprise/assistant/credential/use') {
      if (useMode === 'hang') return 'hang'
      off = []
      return { kind: body.kind, now_using: body.agents, not_switched: [] }
    }
    if (url === '/api/enterprise/assistant/credential' && method === 'get') {
      return { agent: null, name: config?.params?.name, set: true, current: 'subscription', use: '' }
    }
    if (url === '/api/agents') return [{ name: 'trinity-system', status: 'running', is_system: true }, ...present.map((name) => ({ name, status: 'running' }))]
    if (url === '/api/agents/autonomy-status') return {}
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

const BUILD = `/api/enterprise/assistant/designs/${DESIGN_ID}/build`
const TURN = '/api/enterprise/assistant/turn'
const final = (text, cards = []) => ({ status: 'final', conversation_id: 'c1', text, cards, allowance: ALLOWANCE })
const posted = (url) => calls.filter((c) => c.url === url && c.method === 'post')
const designCard = {
  action: 'build', design_id: DESIGN_ID,
  design: { title: 'Agency', summary: 'A front door over research and writing.', to_do_after: [],
    agents: DESIGN.map((name) => ({ name, job: 'work', credentials: [], schedule: null, calls: [] })) },
}

describe('first system build (ent#1449)', () => {
  let wrapper
  const findCard = (words) => wrapper.findAll('[data-testid="assistant-card"]').find((c) => c.text().includes(words))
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
  const say = async (text) => {
    await wrapper.get('[data-testid="assistant-input"]').setValue(text)
    await wrapper.get('[data-testid="assistant-input"]').trigger('keydown', { key: 'Enter' })
    await flushPromises()
  }

  beforeEach(async () => {
    vi.useFakeTimers()
    calls.length = 0
    turns = []
    present = []
    buildMode = 'ok'
    off = []
    moving = []
    useMode = 'ok'
    localStorage.clear()
    sessionStorage.clear()
    await mountWidget()
  })
  afterEach(() => {
    wrapper.unmount()
    vi.useRealTimers()
  })

  describe('the build card after a reload (item 1)', () => {
    const offerAndPress = async () => {
      turns = [final('Here is the design.', [designCard])]
      await say('build me the agency team')
      await button(findCard('Build "Agency"'), 'Build').trigger('click')
      await flushPromises()
    }

    it('built while the page reloaded: shows what was created and offers no second Build', async () => {
      buildMode = 'hang'
      await offerAndPress()
      wrapper.unmount()
      await mountWidget()          // the reload: the conversation comes back from this browser
      await vi.advanceTimersByTimeAsync(120000)
      await flushPromises()
      const card = findCard('Build "Agency"')
      expect(button(card, 'Build')).toBeFalsy()
      expect(button(card, 'Not now')).toBeFalsy()
      expect(card.text()).toContain('Done.')
      expect(card.text()).toContain('agency-front, agency-research, agency-writer')
      expect(posted(BUILD)).toHaveLength(1)
      // The assistant hears the outcome the reload took from it, once.
      const told = posted(TURN).filter((c) => /^Done: Build "Agency"/.test(c.body.message))
      expect(told).toHaveLength(1)
    })

    it('part of it built: names what is on the instance and what is not', async () => {
      buildMode = 'hang'
      await offerAndPress()
      present = ['agency-front']    // only one was made before the build stopped
      wrapper.unmount()
      await mountWidget()
      await vi.advanceTimersByTimeAsync(120000)
      await flushPromises()
      const card = findCard('Build "Agency"')
      expect(button(card, 'Build')).toBeFalsy()
      expect(card.text()).toContain('Not sure it all worked.')
      expect(card.text()).toContain('agency-front')
      expect(card.text()).toMatch(/Not on this instance: agency-research, agency-writer/)
    })

    it('nothing there yet after a reload: still "Building…" past 60 s, Build offered again only at 10 minutes from the press', async () => {
      // Validation sJ7o4hx-4pdJkz1q9hKD3Q: a system build takes minutes before its first agent exists.
      // Read as "the press never reached the instance" after 60 s, a live Build came back mid-build.
      buildMode = 'hang'
      await offerAndPress()
      present = []                  // the build is still running: no agent made yet
      wrapper.unmount()
      await mountWidget()
      await vi.advanceTimersByTimeAsync(120000)
      await flushPromises()
      let card = findCard('Build "Agency"')
      expect(button(card, 'Build')).toBeFalsy()
      expect(button(card, 'Not now')).toBeFalsy()
      expect(card.text()).toContain('Building…')
      await vi.advanceTimersByTimeAsync(9 * 60000)   // 11 minutes from the press: the build cannot still be running
      await flushPromises()
      card = findCard('Build "Agency"')
      expect(button(card, 'Build')).toBeTruthy()
      expect(card.text()).not.toContain('Building…')
      expect(posted(BUILD)).toHaveLength(1)
    })

    it('the 10 minutes run from the press, not from the offer or the reload: the press time (`since`) is recorded', async () => {
      // The card carries a `since` from when it was offered; the press must replace it, and a reload must keep it.
      buildMode = 'hang'
      turns = [final('Here is the design.', [designCard])]
      await say('build me the agency team')
      await vi.advanceTimersByTimeAsync(5 * 60000)   // they read the design for 5 minutes, then press
      await button(findCard('Build "Agency"'), 'Build').trigger('click')
      await flushPromises()
      present = []                                   // the build is still running: no agent made yet
      await vi.advanceTimersByTimeAsync(3 * 60000)   // the page stays open 3 minutes, then reloads
      wrapper.unmount()
      await mountWidget()
      await vi.advanceTimersByTimeAsync(6 * 60000)   // 9 minutes from the press: it may still be building
      await flushPromises()
      expect(button(findCard('Build "Agency"'), 'Build')).toBeFalsy()
      expect(findCard('Build "Agency"').text()).toContain('Building…')
      await vi.advanceTimersByTimeAsync(2 * 60000)   // 11 minutes from the press, 8 from the reload
      await flushPromises()
      expect(button(findCard('Build "Agency"'), 'Build')).toBeTruthy()
    })

    it('a reload after the build answered keeps it done', async () => {
      await offerAndPress()
      expect(findCard('Build "Agency"').text()).toContain('Done.')
      wrapper.unmount()
      await mountWidget()
      await flushPromises()
      expect(button(findCard('Build "Agency"'), 'Build')).toBeFalsy()
      expect(findCard('Build "Agency"').text()).toContain('Done.')
    })
  })

  describe('switching many agents onto the subscription (item 4)', () => {
    it('shows how many are on it as it goes, before the switch answers', async () => {
      const nine = Array.from({ length: 9 }, (_, i) => `agent-${i + 1}`)
      present = nine
      off = [...nine]
      useMode = 'hang'
      turns = [final('Shall I switch them?', [{ action: 'use-claude', kind: 'subscription', agents: nine }])]
      await say('put them on my subscription')
      const card = () => findCard('on these agents')
      await button(card(), 'Yes, switch them').trigger('click')
      await flushPromises()
      await vi.advanceTimersByTimeAsync(31000)
      await flushPromises()
      const text = card().text()
      expect(text).toMatch(/[1-9] of 9 on your subscription/)
      const bar = card().find('[role="progressbar"]')
      expect(Number(bar.attributes('aria-valuenow'))).toBeGreaterThan(0)
    })
  })
})
