// @vitest-environment jsdom
/**
 * #5069 — the sidebar's chat half of #4518. #4569 made the agent row's tile
 * follow the display label; the chat rows under it (Starred, the date groups
 * such as Today, Archived) and the chat search results kept passing the slug,
 * so one agent showed `ZD` in its row and `AP` beside each of its chats.
 *
 * Mounted: the real PortalSidebar with the real PortalChatRow and PortalAvatar.
 * Setup follows portalSidebarAvatarDisplayLabel.mount.spec.js.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'

vi.mock('@/stores/auth', () => ({
  useAuthStore: () => ({ isAuthenticated: true, authHeader: {}, userEmail: 'me@example.com', logout: vi.fn() }),
}))
vi.mock('axios', () => {
  const inst = () => ({
    get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn(),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    defaults: { headers: { common: {} } },
  })
  return { default: Object.assign(inst(), { create: inst }) }
})

import PortalSidebar from '@/components/portal/PortalSidebar.vue'
import PortalChatRow from '@/components/portal/PortalChatRow.vue'
import PortalAvatar from '@/components/portal/PortalAvatar.vue'

globalThis.ResizeObserver = globalThis.ResizeObserver || class { observe() {} unobserve() {} disconnect() {} }

const LABELLED = { name: 'ap-ptl-desk', display_label: 'Zeta Desk', avatar_url: null, playbooks: [] }
const PLAIN = { name: 'ops-scout', display_label: null, avatar_url: null, playbooks: [] }
const NOW = new Date().toISOString()

let router
beforeEach(async () => {
  setActivePinia(createPinia())
  router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/workspace', component: { template: '<div />' } }],
  })
  await router.push('/workspace')
  await router.isReady()
})

function sidebar(props) {
  return mount(PortalSidebar, {
    props: { roster: [LABELLED, PLAIN], threads: [], loadingRoster: false, isPlatformSession: true, ...props },
    global: { plugins: [router] },
  })
}

const tilesIn = (w) => w.findAllComponents(PortalAvatar).map((c) => ({ name: c.props('name'), text: c.text() }))

describe('#5069 sidebar chat rows follow the display label', () => {
  it('a Today chat row draws the same tile as the agent row', () => {
    const w = sidebar({ threads: [{ session_id: 's1', agent_name: 'ap-ptl-desk', title: 'Hello', last_message_at: NOW }] })
    const row = w.findComponent(PortalChatRow)
    expect(row.exists()).toBe(true)
    expect(tilesIn(row)).toEqual([{ name: 'Zeta Desk', text: 'ZD' }])
    w.unmount()
  })

  it('starred and archived rows too', async () => {
    const w = sidebar({
      threads: [
        { session_id: 's1', agent_name: 'ap-ptl-desk', title: 'Pinned', starred: true, last_message_at: NOW },
        { session_id: 's2', agent_name: 'ap-ptl-desk', title: 'Closed', archived_at: NOW, last_message_at: NOW },
      ],
    })
    const archivedToggle = w.find('[data-testid="sidebar-archived-toggle"]')
    expect(archivedToggle.exists()).toBe(true)
    await archivedToggle.trigger('click')
    const rows = w.findAllComponents(PortalChatRow)
    expect(rows.length).toBe(2)
    for (const r of rows) expect(tilesIn(r)).toEqual([{ name: 'Zeta Desk', text: 'ZD' }])
    w.unmount()
  })

  it('a multi-agent chat row labels each participant, and an unlabelled one keeps its slug', () => {
    const w = sidebar({
      threads: [{ id: 'r1', is_room: true, agent_names: ['ap-ptl-desk', 'ops-scout'], title: 'Both', last_message_at: NOW }],
    })
    const row = w.findComponent(PortalChatRow)
    expect(tilesIn(row)).toEqual([
      { name: 'Zeta Desk', text: 'ZD' },
      { name: 'ops-scout', text: 'OS' },
    ])
    w.unmount()
  })

  it('a chat whose agent is not on the roster keeps its slug', () => {
    const w = sidebar({ threads: [{ session_id: 's9', agent_name: 'gone-agent', title: 'Old', last_message_at: NOW }] })
    expect(tilesIn(w.findComponent(PortalChatRow))).toEqual([{ name: 'gone-agent', text: 'GA' }])
    w.unmount()
  })

  it('an off-roster slug named like an object member keeps its slug too', () => {
    const w = sidebar({ threads: [{ session_id: 's9', agent_name: 'constructor', title: 'Old', last_message_at: NOW }] })
    expect(tilesIn(w.findComponent(PortalChatRow)).map((t) => t.name)).toEqual(['constructor'])
    w.unmount()
  })
})

describe('#5069 sidebar chat search results follow the display label', () => {
  it('a search hit draws the same tile as the agent row', () => {
    const w = sidebar({
      search: 'hello',
      searchResults: [{ session_id: 's1', agent_name: 'ap-ptl-desk', title: 'Hello', snippet: 'Привіт Світ' }],
    })
    const hit = w.findAll('button').find((b) => b.text().includes('Привіт Світ'))
    expect(hit).toBeTruthy()
    expect(tilesIn(hit)).toEqual([{ name: 'Zeta Desk', text: 'ZD' }])
    w.unmount()
  })
})
