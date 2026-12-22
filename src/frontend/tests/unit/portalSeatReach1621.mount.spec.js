// @vitest-environment jsdom
/**
 * trinity-enterprise#1621 — a seated person sees, on the agent's Info tab, what
 * their seat gives them there ("Your access").
 *
 * The agent page payload carries `works_in_full`: true (the agent works in full
 * for them), false (their seat would, and the owner's switch is off), null
 * (anyone else, or a value the server could not read). Only true and false
 * render; null and an absent field render nothing, so a fault makes no claim.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount, shallowMount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'

vi.mock('@/stores/auth', () => ({
  useAuthStore: () => ({ isAuthenticated: true, authHeader: {}, logout: vi.fn() }),
}))
vi.mock('axios', () => {
  const mk = () => ({
    get: vi.fn(async () => ({ data: {} })), post: vi.fn(), put: vi.fn(), delete: vi.fn(),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    defaults: { headers: { common: {} } },
  })
  return {
    default: Object.assign(
      { get: vi.fn(async () => ({ data: {} })), post: vi.fn(), put: vi.fn(), delete: vi.fn(), create: mk },
      { interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
        defaults: { headers: { common: {} } } },
    ),
  }
})

import PortalAgentReach from '@/components/portal/PortalAgentReach.vue'
import PortalAgentDetails from '@/components/portal/PortalAgentDetails.vue'
import { useClientPortalStore } from '@/stores/clientPortal'
import { clearPortalAgentPageCache } from '@/composables/usePortalAgentPage'

globalThis.ResizeObserver = globalThis.ResizeObserver || class { observe() {} unobserve() {} disconnect() {} }

const FULL = "You have a seat on this agent, so it works in full for you: it does for you what it does for its " +
  "owner. That includes the agent's secrets, such as its .env file, even though you cannot open them " +
  "yourself in Files. Through Trinity, it cannot change its own settings, credentials or " +
  "sharing for you: ask the agent's owner for that. It can set up a schedule for you here; the schedule " +
  'is yours and ends with your seat.'
const OFF = "You have a seat on this agent, but its owner has turned off full work for seated people here."
const OFF_RUNS = OFF + " It works for you as for anyone it is shared with: it runs only the commands its owner " +
  'allows for everyone.'
const OFF_REFUSED = OFF + ' Until the owner turns it back on, this agent does not take your messages.'

describe('the "Your access" block', () => {
  it('says the agent works in full, word for word', () => {
    const w = mount(PortalAgentReach, { props: { worksInFull: true } })
    expect(w.find('h2').text()).toBe('Your access')
    expect(w.find('[data-testid="portal-agent-reach-full"]').text()).toBe(FULL)
    expect(w.text()).not.toContain('turned off')
  })

  it.each([
    ['the turn runs', true, OFF_RUNS],
    ['the turn is refused', false, OFF_REFUSED],
    ['the server could not tell', null, OFF],
    ['the field is absent', undefined, OFF],
  ])('says the owner turned it off, word for word: %s', (_case, turnRuns, expected) => {
    const w = mount(PortalAgentReach, { props: { worksInFull: false, turnRuns } })
    expect(w.find('h2').text()).toBe('Your access')
    expect(w.find('[data-testid="portal-agent-reach-off"]').text()).toBe(expected)
    expect(w.text()).not.toContain('works in full for you')
  })

  it.each([[null], [undefined]])('renders nothing for %s', (value) => {
    const w = mount(PortalAgentReach, { props: { worksInFull: value } })
    expect(w.find('[data-testid="portal-agent-reach"]').exists()).toBe(false)
    expect(w.text()).toBe('')
  })

  it('renders nothing when the prop is left out', () => {
    const w = mount(PortalAgentReach)
    expect(w.find('[data-testid="portal-agent-reach"]').exists()).toBe(false)
  })

  it('names no seat kind', () => {
    for (const props of [{ worksInFull: true }, { worksInFull: false, turnRuns: true }, { worksInFull: false, turnRuns: false }]) {
      const text = mount(PortalAgentReach, { props }).text()
      expect(text).not.toMatch(/primary|approver|collaborator|viewer/i)
    }
  })
})

describe('the Info tab passes the page payload through', () => {
  let router
  beforeEach(() => {
    setActivePinia(createPinia())
    clearPortalAgentPageCache()
    router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:p(.*)*', component: { template: '<div />' } }] })
  })

  async function details(payload) {
    const store = useClientPortalStore()
    store.fetchAgentPage = vi.fn(async () => payload)
    const w = shallowMount(PortalAgentDetails, {
      props: { agentName: 'scout', agent: { name: 'scout' }, threads: [] },
      global: { plugins: [router] },
    })
    await flushPromises()
    return w
  }

  it.each([[true], [false], [null]])('works_in_full %s reaches the block', async (value) => {
    const w = await details({ agent_name: 'scout', header: { name: 'scout' }, works_in_full: value })
    expect(w.findComponent(PortalAgentReach).props('worksInFull')).toBe(value)
  })

  it.each([[true], [false], [null]])('turn_runs %s reaches the block', async (value) => {
    const w = await details({ agent_name: 'scout', header: { name: 'scout' }, works_in_full: false, turn_runs: value })
    expect(w.findComponent(PortalAgentReach).props('turnRuns')).toBe(value)
  })

  it('a payload without the field passes null', async () => {
    const w = await details({ agent_name: 'scout', header: { name: 'scout' } })
    expect(w.findComponent(PortalAgentReach).props('worksInFull')).toBe(null)
    expect(w.findComponent(PortalAgentReach).props('turnRuns')).toBe(null)
  })

  it('sits under the description and above the role card', async () => {
    const w = await details({ agent_name: 'scout', header: { name: 'scout', description: 'd' }, works_in_full: true })
    const html = w.html()
    const reach = html.indexOf('portal-agent-reach-stub')
    expect(reach).toBeGreaterThan(html.indexOf('>d</p>'))
    expect(reach).toBeLessThan(html.indexOf('portal-agent-role-stub'))
  })
})
