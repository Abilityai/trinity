// @vitest-environment jsdom
/**
 * #5069 — the Info rail half of #4518. An agent with a display label and no
 * avatar image shows the SAME avatar tile (initials and colour) in the rail's
 * Info tab as in the header, the sidebar and the briefing. PortalAgentDetails
 * passed the slug (`agentName`) to PortalAvatar while the text beside it
 * showed the label.
 *
 * Mounted: the real PortalAgentDetails (shallow) with the real PortalAvatar.
 * Setup follows portalMemberTierDetails.mount.spec.js.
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

import PortalAgentDetails from '@/components/portal/PortalAgentDetails.vue'
import PortalAvatar from '@/components/portal/PortalAvatar.vue'

globalThis.ResizeObserver = globalThis.ResizeObserver || class { observe() {} unobserve() {} disconnect() {} }

let router
beforeEach(() => {
  setActivePinia(createPinia())
  router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:p(.*)*', component: { template: '<div />' } }] })
})

async function details(agent) {
  const w = shallowMount(PortalAgentDetails, {
    props: { agentName: agent.name, agent, threads: [] },
    global: { plugins: [router], stubs: { PortalAvatar: false } },
  })
  await flushPromises()
  return w
}

describe('#5069 the Info tab avatar follows the display label', () => {
  it('uses the label for initials, tint and title, like the header', async () => {
    const w = await details({ name: 'ap-ptl-desk', display_label: 'Zeta Desk', avatar_url: null })
    const tile = w.find('[data-testid="portal-agent-details"]').findComponent(PortalAvatar)
    expect(tile.exists()).toBe(true)
    expect(tile.props('name')).toBe('Zeta Desk')
    expect(tile.text()).toBe('ZD')
    // The tile's root is preceded by a template comment, so read the span.
    expect(tile.find('span').attributes('title')).toBe('Zeta Desk')
    // Same tint as a tile drawn from the label itself, i.e. the header's.
    const labelTile = mount(PortalAvatar, { props: { name: 'Zeta Desk', avatarUrl: null, size: 28 } })
    expect(tile.find('span').attributes('style')).toBe(labelTile.find('span').attributes('style'))
    labelTile.unmount()
    w.unmount()
  })

  it('falls back to the slug when the agent has no label', async () => {
    const w = await details({ name: 'ap-ptl-desk', display_label: null, avatar_url: null })
    const tile = w.find('[data-testid="portal-agent-details"]').findComponent(PortalAvatar)
    expect(tile.props('name')).toBe('ap-ptl-desk')
    expect(tile.text()).toBe('AP')
    w.unmount()
  })
})
