// @vitest-environment jsdom
/**
 * trinity-enterprise#1616 — a design prepared from nothing is found again from any conversation.
 * Mounted through the real AssistantWidget and the real store.
 *
 * A design's card lived only in the conversation that asked for it, kept in this browser. Started
 * afresh (New conversation) or with that conversation gone, the design could not be reached, and it
 * still held one of the period's builds. Now the panel reads the instance's open designs from the
 * gateway when it opens and on a new conversation, and shows each with Build and Discard; Discard
 * lets it go and frees the build it held.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const JOB = '0f8fad5b-d9cb-469f-a165-70867728950e'
const DESIGN = '11111111-1111-1111-1111-111111111111'
const PREPARED = {
  job_id: JOB, status: 'done', title: 'Review summary', steps_done: 3, steps: 3, holds_build: true,
  hold_ends_at: '2026-12-12T10:00:00+00:00',
  card: { action: 'build', design_id: DESIGN, design: { title: 'Review summary', summary: 'Summarises reviews weekly.',
    agents: [{ name: 'velofix-reviews', job: 'Summarise the week\'s reviews.', calls: [], credentials: [] }] } },
}
const MAKING = { job_id: JOB, status: 'running', title: 'Review summary', steps_done: 1, steps: 3, holds_build: true }
const calls = []
let open
let nudge
let jobRead

vi.mock('@/api', () => {
  const respond = (method, url, body) => {
    calls.push({ method, url, body })
    if (url === '/api/enterprise/assistant/status') {
      return { available: true, contacted: true, reachable: true, plan: 'pro', email: 'a@example.com', allowance: null, leads_setup: false,
        trial_terms: { version: 't0', url: '', accepted: 't0' }, profile_known: true, ...(nudge ? { nudge } : {}) }
    }
    if (url === `/api/enterprise/assistant/jobs/${JOB}`) return jobRead
    if (url === '/api/enterprise/assistant/designs/open') return { designs: open }
    if (url === `/api/enterprise/assistant/jobs/${JOB}/discard`) return { job_id: JOB, discarded: true }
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

const designCards = (w) => w.findAll('[data-testid="assistant-card"]').filter((c) => c.text().includes('Review summary'))

describe('a prepared design is found again from any conversation (ent#1616)', () => {
  let wrapper

  beforeEach(async () => {
    setActivePinia(createPinia())
    localStorage.clear()
    calls.length = 0
    open = [PREPARED]
    nudge = null
    jobRead = null
    wrapper = mount(AssistantWidget, { attachTo: document.body })
    await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
    await flushPromises()
  })
  afterEach(() => wrapper.unmount())

  it('opening the panel shows the prepared design with Build and Discard', async () => {
    const cards = designCards(wrapper)
    expect(cards).toHaveLength(1)
    const buttons = cards[0].findAll('button').map((b) => b.text())
    expect(buttons).toContain('Build')
    expect(cards[0].find('[data-testid="assistant-discard"]').exists()).toBe(true)
  })

  it('a new conversation shows it again, once', async () => {
    const store = useAssistantStore()
    await store.newConversation()
    await flushPromises()
    expect(designCards(wrapper)).toHaveLength(1)
    await store.loadOpenDesigns()            // read again: not shown twice
    await flushPromises()
    expect(designCards(wrapper)).toHaveLength(1)
  })

  it('Discard lets it go at the gateway and says the build it held is free', async () => {
    await designCards(wrapper)[0].get('[data-testid="assistant-discard"]').trigger('click')
    await flushPromises()
    expect(calls.filter((c) => c.method === 'post' && c.url.endsWith('/discard')).map((c) => c.url))
      .toEqual([`/api/enterprise/assistant/jobs/${JOB}/discard`])
    expect(designCards(wrapper)[0].text()).toContain('Discarded')
    expect(designCards(wrapper)[0].findAll('button').map((b) => b.text())).not.toContain('Build')
  })

  it('with nothing open the panel shows nothing more', async () => {
    open = []
    const store = useAssistantStore()
    await store.newConversation()
    await flushPromises()
    expect(designCards(wrapper)).toHaveLength(0)
  })

  it('a status read that brings a new line from the assistant keeps the design card (W1)', async () => {
    nudge = { text: 'Connect a model in Settings next.', key: 'stage-model' }
    await useAssistantStore().loadStatus()
    await flushPromises()
    expect(wrapper.text()).toContain('Connect a model in Settings next.')
    expect(designCards(wrapper)).toHaveLength(1)
  })
})

describe('a design in the making discarded somewhere else (ent#1616 W2)', () => {
  let wrapper
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['setTimeout'] })
    setActivePinia(createPinia())
    localStorage.clear()
    calls.length = 0
    open = [MAKING]
    nudge = null
    jobRead = { job_id: JOB, status: 'failed', discarded: true, steps_done: 1, steps: 3, reason: 'discarded' }
  })
  afterEach(() => { wrapper?.unmount(); vi.useRealTimers() })

  it('ends as discarded, and the assistant is not told it failed', async () => {
    wrapper = mount(AssistantWidget, { attachTo: document.body })
    await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
    await flushPromises()
    expect(designCards(wrapper)).toHaveLength(1)
    await vi.advanceTimersByTimeAsync(5000)
    await flushPromises()
    const card = designCards(wrapper)[0]
    expect(card.text()).toContain('Discarded')
    expect(card.text()).not.toContain('It did not pass the check')
    const told = calls.filter((c) => c.method === 'post' && JSON.stringify(c.body || '').includes("That didn't work"))
    expect(told).toHaveLength(0)
  })
})

describe('a design in the making that is finished while the panel follows it (ent#1616 review)', () => {
  let wrapper
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['setTimeout'] })
    setActivePinia(createPinia())
    localStorage.clear()
    calls.length = 0
    open = [MAKING]
    nudge = null
    jobRead = { job_id: JOB, status: 'done', steps_done: 3, steps: 3, card: PREPARED.card }
  })
  afterEach(() => { wrapper?.unmount(); vi.useRealTimers() })

  it('reaches done and then shows Build and Discard, and Discard lets it go', async () => {
    wrapper = mount(AssistantWidget, { attachTo: document.body })
    await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
    await flushPromises()
    expect(designCards(wrapper)).toHaveLength(1)
    await vi.advanceTimersByTimeAsync(5000)
    await flushPromises()
    const card = designCards(wrapper)[0]
    expect(card.text()).toContain('Build')
    const discard = card.find('[data-testid="assistant-discard"]')
    expect(discard.exists()).toBe(true)
    await discard.trigger('click')
    await flushPromises()
    expect(calls.filter((c) => c.method === 'post' && c.url === `/api/enterprise/assistant/jobs/${JOB}/discard`)).toHaveLength(1)
  })
})
