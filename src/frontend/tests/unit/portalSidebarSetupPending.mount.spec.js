// @vitest-environment jsdom
/**
 * ent#1201 — the sidebar while a member's assistant is being set up.
 *
 * An empty roster whose roster read says the viewer's agent is being set up
 * shows that one line, never "No agents shared with you yet — ask whoever
 * invited you". A member's row shows no chip while its assistant is starting,
 * and "Restarting" (never an account) when it is stopped outside a hand-over.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'

vi.mock('@/stores/auth', () => ({
  useAuthStore: () => ({ isAuthenticated: true, authHeader: {}, userEmail: 'me@example.com', logout: vi.fn() }),
}))
vi.mock('axios', () => {
  const inst = () => ({
    get: vi.fn(async () => ({ data: {} })), post: vi.fn(), put: vi.fn(), delete: vi.fn(),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    defaults: { headers: { common: {} } },
  })
  return { default: Object.assign(inst(), { create: inst }) }
})

import PortalSidebar from '@/components/portal/PortalSidebar.vue'
import { usePortalProgressStore } from '@/stores/portalProgress'

globalThis.ResizeObserver = globalThis.ResizeObserver || class { observe() {} unobserve() {} disconnect() {} }

let router
beforeEach(async () => {
  setActivePinia(createPinia())
  router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/workspace', component: { template: '<div />' } }] })
  await router.push('/workspace')
  await router.isReady()
})

const sidebar = (props) => mount(PortalSidebar, {
  props: { roster: [], threads: [], loadingRoster: false, isPlatformSession: true, workspaceOnly: true, ...props },
  global: { plugins: [router] },
})
const MEMBER = { name: 'bob-assistant', is_member_agent: true, owned: false,
                 owner: 'ops-account@example.com', availability: 'stopped' }

describe('ent#1201 the sidebar while the assistant is being set up', () => {
  it('an empty roster that is being set up says so, and only that', () => {
    const w = sidebar({ setupPending: true })
    const line = w.find('[data-testid="portal-sidebar-setup-pending"]')
    expect(line.exists()).toBe(true)
    expect(line.text()).toBe('Your assistant is being set up')
    expect(w.text()).not.toContain('No agents shared with you yet')
    w.unmount()
  })

  it('past the ceiling it says what the stage says', () => {
    const w = sidebar({ setupPending: true, setupOverdue: true })
    expect(w.find('[data-testid="portal-sidebar-setup-pending"]').text())
      .toBe('This is taking longer than usual.')
    w.unmount()
  })

  // trinity-enterprise#1226: only once the team has been told does the line say so.
  it('stalled says the team has been told, at once and over the overdue line', () => {
    for (const setupOverdue of [false, true]) {
      const w = sidebar({ setupPending: true, setupOverdue, setupStalled: true })
      expect(w.find('[data-testid="portal-sidebar-setup-pending"]').text())
        .toBe("We couldn't set up your assistant yet — the team has been told.")
      w.unmount()
    }
  })

  it('without the stalled flag it never says the team has been told', () => {
    for (const setupOverdue of [false, true]) {
      const w = sidebar({ setupPending: true, setupOverdue })
      expect(w.text()).not.toContain('the team has been told')
      w.unmount()
    }
  })

  // trinity-enterprise#1226: the dot beside the line. jsdom lays nothing out,
  // so these pin the classes that decide its box; the rendered size and
  // place are measured in a browser.
  const dot = (w) => w.find('[data-testid="portal-sidebar-setup-pending"] > span')

  it('the dot keeps its full size when the line wraps: it is a flex item that never shrinks', () => {
    for (const setupStalled of [false, true]) {
      const d = dot(sidebar({ setupPending: true, setupStalled }))
      expect(d.classes()).toEqual(expect.arrayContaining(['w-1.5', 'h-1.5', 'rounded-full', 'shrink-0']))
    }
  })

  it('the dot pulses while the set-up is still going, and not once the team has been told', () => {
    for (const setupOverdue of [false, true]) {
      expect(dot(sidebar({ setupPending: true, setupOverdue })).classes())
        .toContain('motion-safe:animate-pulse')
      expect(dot(sidebar({ setupPending: true, setupOverdue, setupStalled: true })).classes().join(' '))
        .not.toMatch(/animate-pulse/)
    }
  })

  it('on a wrapped line the dot sits on the first line, beside the text', () => {
    const w = sidebar({ setupPending: true, setupStalled: true })
    const line = w.find('[data-testid="portal-sidebar-setup-pending"]')
    expect(line.classes()).toContain('items-start')
    expect(line.classes()).not.toContain('items-center')
    expect(line.element.firstElementChild).toBe(dot(w).element)
    // Centred on the first line box, whatever the line height.
    expect(dot(w).classes()).toContain('mt-[calc((1lh-0.375rem)/2)]')
  })

  it('without the flag the empty roster is unchanged', () => {
    const w = sidebar({})
    expect(w.text()).toContain('No agents shared with you yet')
    expect(w.find('[data-testid="portal-sidebar-setup-pending"]').exists()).toBe(false)
    w.unmount()
  })

  it("a member's row has no chip while its assistant is starting", async () => {
    usePortalProgressStore().byAgent[MEMBER.name] = { loading: false, loaded: true, error: null,
      steps: [{ key: 'assistant_ready', state: 'in_progress' }] }
    const w = sidebar({ roster: [MEMBER] })
    await flushPromises()
    expect(w.text()).not.toMatch(/Restarting|Stopped|Unavailable/)
    w.unmount()
  })

  it("a member's stopped row reads Restarting and names no account", async () => {
    const w = sidebar({ roster: [MEMBER] })
    await flushPromises()
    expect(w.text()).toContain('Restarting')
    expect(w.html()).not.toMatch(/ops-account|its owner/)
    w.unmount()
  })
})
