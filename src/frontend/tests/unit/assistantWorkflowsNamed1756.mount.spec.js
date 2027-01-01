// @vitest-environment jsdom
/**
 * trinity-enterprise#1756 Must 4 — the workflows card's heading takes the name the
 * instance answered, never the model's. Mounted through the real AssistantWidget and the
 * real store, so the card's `named` event has to reach `store.nameWorkflowsCard` through
 * the widget's `@named` wiring: delete that line and the heading keeps the model's words.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const ALLOWANCE = { plan: 'free', period_hours: 24, messages_left: 20, messages_limit: 25, builds_left: 0, builds_limit: 1, reached: null, resets_at: null }
let turns

vi.mock('@/api', () => {
  const respond = (method, url) => {
    if (url === '/api/enterprise/assistant/status') {
      return { available: true, contacted: true, reachable: true, plan: 'free', email: null, allowance: null, leads_setup: true,
        trial_terms: { version: 't0', url: '', accepted: 't0' }, profile_known: true }
    }
    if (url === '/api/onboarding/first-run') return { first_run: false, seeded_agents: [], own_agent_count: 1 }
    if (url === '/api/enterprise/assistant/turn' || url === '/api/enterprise/assistant/turn/continue') {
      return turns.shift() || { status: 'final', conversation_id: 'c1', text: 'Thanks.', cards: [], allowance: ALLOWANCE }
    }
    if (url === '/api/enterprise/workflows/w2/form') {
      return { workflow: { id: 'w2', name: 'Payroll as saved' }, version: 4, definition: { name: 'Payroll as saved', stations: [] } }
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
import { useAssistantStore } from '@/stores/assistant'

const CARD = { action: 'workflows', changes: [{ kind: 'pause', workflow: 'w2', name: 'Model words' }] }

describe('the workflows card heading takes the name read from the instance (ent#1756 Must 4)', () => {
  let wrapper
  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
    turns = [{ status: 'final', conversation_id: 'c1', text: 'Here.', cards: [CARD], allowance: ALLOWANCE }]
  })
  afterEach(() => { wrapper?.unmount() })

  it('the card reads the saved workflow and the widget hands its name to the store', async () => {
    wrapper = mount(AssistantWidget, { attachTo: document.body, global: { stubs: { HelpChatWidget: { template: '<div />' } } } })
    await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="assistant-input"]').setValue('switch off payroll')
    await wrapper.get('[data-testid="assistant-input"]').trigger('keydown', { key: 'Enter' })
    await flushPromises()

    const card = wrapper.get('[data-testid="assistant-workflows"]').element.closest('[data-testid="assistant-card"]')
    expect(card).not.toBeNull()
    await vi.waitFor(() => expect(card.textContent).toContain('Workflows: switch off Payroll as saved'))
    expect(card.textContent).not.toContain('Model words')
    const entry = useAssistantStore().messages.flatMap((m) => m.cards || []).find((c) => c.card?.action === 'workflows')
    expect(entry.label).toBe('Workflows: switch off Payroll as saved')
  })
})
