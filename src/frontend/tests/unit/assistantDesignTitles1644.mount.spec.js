// @vitest-environment jsdom
/**
 * trinity-enterprise#1644 — the design card names each agent by its role title, not its slug.
 * Mounted through the real AssistantWidget and the real store.
 *
 * A design from scratch now carries a role title per agent. The card kept only each agent's
 * `name` (the slug) and `job`, so the person read `maple-dental-billing` before Build. The title
 * is now the agent's name on the card, with the slug as a quiet second line; a design with no
 * title shows as before. The same holds for a design in the making, once it is ready.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const JOB = '0f8fad5b-d9cb-469f-a165-70867728950e'
const DESIGN = '11111111-1111-1111-1111-111111111111'
const TITLED = { action: 'build', design_id: DESIGN, design: { title: 'Dental office', summary: 'Runs the front desk and billing.',
  agents: [
    { name: 'maple-dental-billing', title: 'Billing Coordinator', job: 'Chases unpaid invoices.', calls: [], credentials: [] },
    { name: 'maple-dental-desk', title: 'Front Desk Lead', job: 'Books appointments.', calls: [], credentials: [] },
  ] } }
const UNTITLED = { action: 'build', design_id: DESIGN, design: { title: 'Dental office', summary: '',
  agents: [{ name: 'maple-dental-billing', job: 'Chases unpaid invoices.', calls: [], credentials: [] }] } }
let open
let jobRead

vi.mock('@/api', () => {
  const respond = (method, url) => {
    if (url === '/api/enterprise/assistant/status') {
      return { available: true, contacted: true, reachable: true, plan: 'pro', email: 'a@example.com', allowance: null, leads_setup: false,
        trial_terms: { version: 't0', url: '', accepted: 't0' }, profile_known: true }
    }
    if (url === `/api/enterprise/assistant/jobs/${JOB}`) return jobRead
    if (url === '/api/enterprise/assistant/designs/open') return { designs: open }
    if (url === '/api/agents') return [{ name: 'mine', status: 'running' }]
    if (url === '/api/agents/autonomy-status') return {}
    if (url === '/api/ops/schedules') return { schedules: [] }
    return {}
  }
  const client = {
    get: vi.fn(async (url) => ({ data: respond('get', url) })),
    post: vi.fn(async (url) => ({ data: respond('post', url) })),
    put: vi.fn(async (url) => ({ data: respond('put', url) })),
    delete: vi.fn(async (url) => ({ data: respond('delete', url) })),
  }
  return { default: client }
})
vi.mock('vue-router', () => ({ useRoute: () => ({ path: '/', params: {}, query: {} }), useRouter: () => ({ push: async () => {} }) }))
vi.mock('@/stores/agents', () => ({ useAgentsStore: () => ({ fetchAgents: async () => {} }) }))

import AssistantWidget from '@/components/assistant/AssistantWidget.vue'

const agentRows = (w) => w.findAll('[data-testid="assistant-design"] li')
const nameOf = (row) => row.get('[data-testid="assistant-design-agent"]').text()
const slugOf = (row) => row.find('[data-testid="assistant-design-slug"]')

async function openPanel() {
  const wrapper = mount(AssistantWidget, { attachTo: document.body })
  await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
  await flushPromises()
  return wrapper
}

describe('a design card names its agents by role title (ent#1644)', () => {
  let wrapper
  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
    jobRead = null
  })
  afterEach(() => { wrapper?.unmount(); vi.useRealTimers() })

  it('shows each role title as the agent\'s name, the slug only as a second line', async () => {
    open = [{ job_id: JOB, status: 'done', title: 'Dental office', card: TITLED }]
    wrapper = await openPanel()
    const rows = agentRows(wrapper)
    expect(rows.map(nameOf)).toEqual(['Billing Coordinator', 'Front Desk Lead'])
    expect(rows.map((r) => slugOf(r).text())).toEqual(['maple-dental-billing', 'maple-dental-desk'])
  })

  it('a design with no titles shows the slug as the name, as before, with no second line', async () => {
    open = [{ job_id: JOB, status: 'done', title: 'Dental office', card: UNTITLED }]
    wrapper = await openPanel()
    const rows = agentRows(wrapper)
    expect(rows.map(nameOf)).toEqual(['maple-dental-billing'])
    expect(slugOf(rows[0]).exists()).toBe(false)
  })

  it('a design in the making shows the role titles once it is ready', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout'] })
    open = [{ job_id: JOB, status: 'running', title: 'Dental office', steps_done: 1, steps: 3 }]
    jobRead = { job_id: JOB, status: 'done', steps_done: 3, steps: 3, card: TITLED }
    wrapper = await openPanel()
    expect(agentRows(wrapper)).toHaveLength(0)
    await vi.advanceTimersByTimeAsync(5000)
    await flushPromises()
    expect(agentRows(wrapper).map(nameOf)).toEqual(['Billing Coordinator', 'Front Desk Lead'])
  })
})
