// @vitest-environment jsdom
/**
 * trinity-enterprise#1350: an agent that runs on the models included with the
 * instance reads as funded, in the header badge and in Settings › General.
 * Both used to fall through to the red "No Auth" / "Not set". An agent with no
 * credential still reads that way.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'

vi.hoisted(() => {
  window.matchMedia = () => ({
    matches: false, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {},
  })
})
const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() }))
vi.mock('@/api', () => ({ default: api }))

import AgentHeader from '@/components/AgentHeader.vue'
import GeneralPane from '@/components/agent-settings/GeneralPane.vue'

const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:p(.*)*', component: { template: '<div/>' } }] })
const agent = { name: 'atlas', status: 'running', runtime: 'opencode', can_share: true, can_delete: true, is_system: false, is_shared: false, autonomy_enabled: false, avatar_url: null }
const SUBS = [{ id: 's1', name: 'team-max' }]

let wrapper
let pinia
beforeEach(() => {
  pinia = createPinia()
  setActivePinia(pinia)
  api.get.mockRejectedValue(new Error('not served'))
})
afterEach(() => { wrapper?.unmount(); wrapper = null; document.body.innerHTML = '' })

const header = (mode, props = {}) => {
  wrapper = mount(AgentHeader, {
    props: { agent, authStatus: { auth_mode: mode }, ...props },
    // The cost row's sparkline draws on a canvas jsdom does not have.
    global: { plugins: [router, pinia], stubs: { SparklineChart: true } },
    attachTo: document.body,
  })
  return wrapper.get('[data-testid="agent-header-funding"]')
}
const pane = async (mode, props = {}) => {
  wrapper = mount(GeneralPane, {
    props: { agent, authStatus: { auth_mode: mode }, resourceLimits: {}, ...props },
    global: { plugins: [pinia], stubs: { InfoPanel: true, ModelSelector: true, TagsEditor: true } },
  })
  await flushPromises()
  return wrapper.get('[data-testid="general-funding"]')
}

describe('header funding badge', () => {
  it('reads as funded, not as an error', () => {
    const badge = header('managed')
    expect(badge.text()).toBe('Included models')
    expect(badge.html()).toContain('Uses the models included with this instance')
    expect(badge.html()).not.toContain('status-danger')
  })

  it.each(['not_configured', 'something_new'])('still reads No Auth in red for %s', (mode) => {
    const badge = header(mode)
    expect(badge.text()).toBe('No Auth')
    expect(badge.html()).toContain('status-danger')
  })

  it('does not call the current choice an API key in the switcher', () => {
    const current = (mode) => {
      const text = header(mode, { subscriptions: SUBS }).get('[data-testid="agent-header-funding-select"] option[value=""]').text()
      wrapper.unmount()
      return text
    }
    expect(current('managed')).toBe('Included models')
    expect(current('api_key')).toBe('API Key')
    expect(current('not_configured')).toBe('API Key')
  })
})

describe('Settings › General › Funding', () => {
  it('names the included models', async () => {
    const row = await pane('managed')
    expect(row.text()).toContain('Included')
    expect(row.text()).toContain('The models included with this instance')
    expect(row.text()).not.toContain('Not set')
    expect(row.html()).not.toContain('status-danger')
  })

  it('names them in the switcher too', async () => {
    const row = await pane('managed', { subscriptions: SUBS })
    expect(row.get('option[value=""]').text()).toBe('Included models')
  })

  it('still reads Not set with no credential', async () => {
    const row = await pane('not_configured')
    expect(row.text()).toContain('Not set')
    expect(row.text()).toContain('No credentials configured')
    expect(row.html()).toContain('status-danger')
  })
})

// trinity-enterprise#1350 (part two): OpenCode is given no price for the
// included models, so a managed turn's cost is not reported. The header showed
// "$0", which reads as free; it now shows the dash a subscription shows.
describe('header cost row', () => {
  const stats = { lifetime_executions: 3, lifetime_cost: 0, cost_24h: 0, avg_daily_cost: 0, daily_breakdown: [] }
  const cost = (mode, tokenStats = stats) => {
    header(mode, { tokenStats })
    return wrapper.get('[data-testid="agent-header-cost"]')
  }

  it('shows a dash, not $0, for an agent on the included models', () => {
    const row = cost('managed')
    expect(row.text()).toContain('Today—')
    expect(row.text()).toContain('Lifetime—')
    expect(row.text()).not.toContain('$0')
    expect(row.html()).toContain('Cost is not reported')
  })

  it('shows a reported cost when there is one', () => {
    expect(cost('managed', { ...stats, lifetime_cost: 0.42, cost_24h: 0.42 }).text()).toContain('Today$0.42')
  })

  it('still shows $0 for an agent on an API key', () => {
    expect(cost('api_key').text()).toContain('Today$0')
  })
})
