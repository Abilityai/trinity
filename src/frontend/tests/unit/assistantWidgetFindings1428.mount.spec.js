// @vitest-environment jsdom
/**
 * Findings inside the assistant panel (abilityai/trinity-enterprise#1428): the
 * widget itself mounted, not the findings component on its own. Pins the one
 * line that joins them: AssistantWidget mounts AssistantFindings and hands it
 * the fleet the panel read, so a proposal naming an agent in that fleet shows a
 * confirm card, one naming anything else shows none, and nothing is changed
 * until the person confirms. Not offered: the panel shows no findings at all.
 */
import { beforeEach, afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const calls = []
let findings

vi.mock('@/api', () => {
  const respond = (method, url, body) => {
    calls.push({ method, url, body })
    if (url === '/api/enterprise/assistant/status') {
      return { available: true, contacted: true, reachable: true, plan: 'free', email: null, allowance: null,
        trial_terms: { version: 't0', url: '', accepted: 't0' }, profile_known: true }
    }
    if (url === '/api/enterprise/assistant/watch/findings') return findings
    if (url === '/api/enterprise/assistant/credential') return { set: false }
    if (url === '/api/agents') return [{ name: 'trinity-system', status: 'running', is_system: true }, { name: 'issue-digest', status: 'running' }]
    if (url === '/api/agents/autonomy-status') return { 'issue-digest': { autonomy_enabled: false } }
    if (url === '/api/ops/schedules') return { schedules: [{ id: 's1', agent_name: 'issue-digest', name: 'Mondays', enabled: true }] }
    if (url === '/api/settings/mcp-external-access') return { enabled: false, source: 'default', advertised_url: 'https://trinity.example/mcp' }
    return {}
  }
  return { default: {
    get: vi.fn(async (url) => ({ data: respond('get', url) })),
    post: vi.fn(async (url, body) => ({ data: respond('post', url, body) })),
    put: vi.fn(async (url, body) => ({ data: respond('put', url, body) })),
    delete: vi.fn(async (url) => ({ data: respond('delete', url) })),
  } }
})
vi.mock('vue-router', () => ({ useRoute: () => ({ path: '/', params: {}, query: {} }), useRouter: () => ({ push: async () => {} }) }))
vi.mock('@/stores/agents', () => ({ useAgentsStore: () => ({ fetchAgents: async () => {} }) }))

import AssistantWidget from '@/components/assistant/AssistantWidget.vue'

const finding = (over = {}) => ({
  id: 'f1', kind: 'runs_all_failed', severity: 'warning', title: 'A schedule keeps failing',
  body: 'Mondays failed 3 times.', proposal: null,
  opened_at: '2026-11-30T08:00:00Z', last_seen_at: '2026-11-30T09:00:00Z', ...over,
})

describe('findings inside the assistant panel', () => {
  let wrapper
  const open = async () => {
    await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
    await flushPromises()
  }

  beforeEach(() => {
    calls.length = 0
    findings = { offered: false }
    localStorage.clear()
    sessionStorage.clear()
    setActivePinia(createPinia())
    wrapper = mount(AssistantWidget, {
      attachTo: document.body,
      global: { stubs: {
        ChatBubble: { props: ['role', 'content'], template: '<div class="bubble">{{ content }}</div>' },
        HelpChatWidget: { template: '<div data-testid="ask-tab">ask</div>' },
      } },
    })
  })
  afterEach(() => { wrapper.unmount(); document.body.innerHTML = '' })

  it('shows a finding, and a confirm card for a proposal naming an agent in the fleet the panel read', async () => {
    findings = { offered: true, available: true, findings: [
      finding({ proposal: { action: 'schedule-off', agent: 'issue-digest', schedule_id: 's1' } }),
      finding({ id: 'f2', title: 'Something elsewhere', proposal: { action: 'schedule-off', agent: 'not-mine', schedule_id: 's9' } }),
    ] }
    await open()
    const section = wrapper.get('[data-testid="assistant-findings"]')
    const shown = section.findAll('[data-testid="assistant-finding"]')
    expect(shown.map((f) => f.text())).toEqual([expect.stringContaining('A schedule keeps failing'), expect.stringContaining('Something elsewhere')])
    expect(shown[0].find('[data-testid="finding-card"]').exists()).toBe(true)     // the fleet reached it
    expect(shown[1].find('[data-testid="finding-card"]').exists()).toBe(false)    // outside the fleet: no card
    expect(calls.filter((c) => c.method !== 'get')).toEqual([])                     // nothing changed unconfirmed
  })

  it('shows no findings when the instance does not offer them', async () => {
    await open()
    expect(calls.some((c) => c.url === '/api/enterprise/assistant/watch/findings')).toBe(true)
    expect(wrapper.find('[data-testid="assistant-findings"]').exists()).toBe(false)
  })
})
