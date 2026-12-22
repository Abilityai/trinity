// @vitest-environment jsdom
/**
 * trinity-enterprise#1860 — a design that failed while it was prepared says why, in words the owner can act on.
 * Mounted through the real AssistantWidget and the real store.
 *
 * The card said "It did not pass the check." for every failed build, whatever stopped it (a builder that stopped
 * ten seconds in had run no check at all). The gateway's job read now carries `said`, one sentence for the owner;
 * the card shows it. A gateway without it gets a sentence that claims no check. The assistant is still told the
 * reason and its detail, as before.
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

const SAID = 'The builder stopped before the agent was made, so nothing was created and nothing of yours changed. ' +
  'Ask me to try again; if it stops again, say "report a problem".'

describe('a design in the making that failed (ent#1860)', () => {
  let wrapper
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['setTimeout'] })
    setActivePinia(createPinia())
    localStorage.clear()
    calls.length = 0
    open = [MAKING]
    nudge = null
  })
  afterEach(() => { wrapper?.unmount(); vi.useRealTimers() })

  async function followed() {
    wrapper = mount(AssistantWidget, { attachTo: document.body })
    await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
    await flushPromises()
    await vi.advanceTimersByTimeAsync(5000)
    await flushPromises()
    return designCards(wrapper)[0]
  }

  it("shows the gateway's sentence, not a check that did not happen", async () => {
    jobRead = { job_id: JOB, status: 'failed', discarded: false, steps_done: 0, steps: 3,
      reason: 'build-agent did not finish: API Error', detail: 'x', said: SAID }
    const card = await followed()
    expect(card.text()).toContain(SAID)
    expect(card.text()).not.toContain('It did not pass the check')
    const told = calls.filter((c) => c.method === 'post' && JSON.stringify(c.body || '').includes("That didn't work"))
    expect(told).toHaveLength(1)
    expect(JSON.stringify(told[0].body)).toContain('build-agent did not finish')     // the assistant still hears why
  })

  it('from a gateway that sends no sentence, claims no check', async () => {
    jobRead = { job_id: JOB, status: 'failed', discarded: false, steps_done: 0, steps: 3,
      reason: 'the builder had a problem', detail: '' }
    const card = await followed()
    expect(card.text()).toContain('It could not be made.')
    expect(card.text()).not.toContain('It did not pass the check')
  })
})
