// @vitest-environment jsdom
/**
 * RT-BEDROCK — an agent the platform runs on Amazon Bedrock says so on its
 * header, and offers no funding switch: the provider is the operator's
 * instance-wide setting, so a subscription picked here would never be used.
 * Mounted, not read as source (#2918).
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'

vi.hoisted(() => {
  window.matchMedia = () => ({
    matches: false, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {},
  })
})

vi.mock('../../src/api', () => {
  const get = async () => ({ data: {} })
  return { default: { get, post: get, put: get, patch: get, delete: get } }
})
vi.mock('../../src/utils/websocket', () => ({
  useWebSocket: () => ({ connect() {}, on() {}, off() {} }),
}))

import AgentHeader from '../../src/components/AgentHeader.vue'

const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:p(.*)*', component: { template: '<div/>' } }] })

const agent = {
  name: 'alpha', status: 'running', runtime: 'claude-code', can_share: true,
  is_system: false, is_shared: false, autonomy_enabled: false, avatar_url: null, display_label: null,
}
const subscriptions = [{ id: 'sub-1', name: 'team-sub' }]

let wrapper
function render(authStatus) {
  wrapper = mount(AgentHeader, {
    props: { agent, authStatus, subscriptions },
    global: { plugins: [router], stubs: { SparklineChart: true } },
    attachTo: document.body,
  })
  return wrapper
}
afterEach(() => { wrapper?.unmount(); wrapper = null; document.body.innerHTML = '' })

const funding = () => wrapper.find('[data-testid="agent-header-funding"]')
const select = () => wrapper.find('[data-testid="agent-header-funding-select"]')

describe('the funding badge under Bedrock', () => {
  it('reads Bedrock and names who set it', () => {
    render({ auth_mode: 'bedrock', subscription_name: null })
    expect(funding().text()).toContain('Bedrock')
    expect(funding().text()).not.toContain('No Auth')
    expect(funding().html()).toContain('Using Amazon Bedrock')
  })

  it('offers no subscription switch, even to an owner with subscriptions', () => {
    render({ auth_mode: 'bedrock', subscription_name: null })
    expect(select().exists()).toBe(false)
  })

  it('keeps the switch for an API-key agent (contrast)', () => {
    render({ auth_mode: 'api_key' })
    expect(funding().text()).toContain('API Key')
    expect(select().exists()).toBe(true)
  })
})
