// @vitest-environment jsdom
/**
 * trinity-enterprise#1419 item 2: a self-serve person's opening ("Let's get an
 * agent of your own working ... Where are you starting from?") says in one
 * short line that the Chief of Staff and the Company Brain are already on the
 * Grid, before the first question, and names the Chief of Staff when it
 * arrives after the opening was written (the #1416 seeding race).
 *
 * Mounted on the ent#1416 greeting harness (assistantGreetingCore1416): the real
 * AssistantWidget, assistant, first-run and network stores; the instance
 * answering through a mocked api, with `leads_setup` on (the assistant-led
 * first session).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const BRAIN = 'cornelius'
const CHIEF = 'corbin'
let present      // the agents the instance has right now, besides trinity-system
let firstRunReads

vi.mock('@/api', () => {
  const respond = (method, url) => {
    if (url === '/api/enterprise/assistant/status') {
      return { available: true, contacted: true, reachable: true, plan: 'free', email: null, allowance: null,
        trial_terms: { version: 't0', url: '', accepted: 't0' }, profile_known: false, leads_setup: true }
    }
    if (url === '/api/onboarding/first-run') {
      firstRunReads += 1
      // The backend lists only the seeded agents present when it is asked.
      const seeded = [CHIEF, BRAIN].filter((n) => present.includes(n))
      return { first_run: true, seeded_agents: seeded, own_agent_count: 0, brain_agent: present.includes(BRAIN) ? BRAIN : null,
        core_agents: seeded, fresh_install: true }
    }
    if (url === '/api/agents') {
      return [{ name: 'trinity-system', status: 'running', is_system: true }, ...present.map((name) => ({ name, status: 'running' }))]
    }
    if (url === '/api/agents/autonomy-status') return {}
    if (url === '/api/ops/schedules') return { schedules: [] }
    return {}
  }
  const client = {
    get: vi.fn(async (url, config) => ({ data: respond('get', url, config) })),
    post: vi.fn(async (url) => ({ data: respond('post', url) })),
    put: vi.fn(async (url) => ({ data: respond('put', url) })),
    delete: vi.fn(async (url) => ({ data: respond('delete', url) })),
  }
  return { default: client }
})
vi.mock('vue-router', () => ({ useRoute: () => ({ path: '/', params: {}, query: {} }), useRouter: () => ({ push: async () => {} }) }))
vi.mock('@/stores/agents', () => ({ useAgentsStore: () => ({ fetchAgents: async () => {}, agents: [] }) }))

import AssistantWidget from '@/components/assistant/AssistantWidget.vue'
import { useNetworkStore } from '@/stores/network'
import { useAssistantStore } from '@/stores/assistant'


const PAIR = 'Your Chief of Staff and Company Brain are already on the Grid.'

describe("the self-serve opening names the pair on the Grid (ent#1419)", () => {
  let wrapper
  const bubbles = () => wrapper.findAll('.bubble').map((b) => b.text())
  const openPanel = async () => {
    await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
    await flushPromises()
  }
  const arrive = async (name) => {
    present = [...present, name]
    useNetworkStore().agents = [{ name: 'trinity-system', is_system: true }, ...present.map((n) => ({ name: n, status: 'running' }))]
    await flushPromises()
  }

  beforeEach(() => {
    present = [CHIEF, BRAIN]
    firstRunReads = 0
    localStorage.clear()
    sessionStorage.clear()
    setActivePinia(createPinia())
    wrapper = mount(AssistantWidget, {
      attachTo: document.body,
      global: { stubs: {
        ChatBubble: { props: ['role', 'content'], template: '<div class="bubble" :data-role="role">{{ content }}</div>' },
        HelpChatWidget: { template: '<div />' },
      } },
    })
  })
  afterEach(() => wrapper.unmount())

  it('one line names both, and the first question still closes the opening', async () => {
    await openPanel()
    const [opening] = bubbles()
    expect(opening).toContain('an agent of your own')
    expect(opening).toContain(PAIR)
    expect(opening.trim().endsWith('Where are you starting from?')).toBe(true)
    expect(opening.indexOf(PAIR)).toBeLessThan(opening.indexOf('Where are you starting from?'))
    expect(wrapper.findAll('[data-testid="assistant-starters"]')).toHaveLength(1)   // the question is asked at once
    expect(useAssistantStore().opening).toContain(PAIR)
  })

  it('the Chief of Staff created after the opening was written is named in it', async () => {
    present = [BRAIN]
    await openPanel()
    expect(bubbles()).toHaveLength(1)
    expect(bubbles()[0]).toContain('Your Company Brain is already on the Grid.')
    await arrive(CHIEF)
    expect(bubbles()).toHaveLength(1)
    expect(bubbles()[0]).toContain(PAIR)
  })

  it('an install without the pair opens as before', async () => {
    present = []
    await openPanel()
    expect(bubbles()[0]).not.toContain('already on the Grid')
    expect(bubbles()[0]).toContain('Where are you starting from?')
  })
})
