// @vitest-environment jsdom
/**
 * Abilityai/trinity#5071 — the floating help launcher (`fixed bottom-6 right-6`)
 * sat on the Brain Orb page's own bottom-right corner: over the "ambient" row of
 * the orb's key legend at 1440 px, and over the mood line of the ambient view at
 * every width.
 *
 * The launcher stands down on that route, the way it does on the agent Chat tab
 * (#3446). Same harness as helpWidgetChatTab.mount.spec.js: the real `App.vue`,
 * the real `HelpChatWidget`, a router carrying the REAL route meta.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { createPinia, setActivePinia } from 'pinia'
import { h } from 'vue'

vi.mock('../../src/utils/websocket', () => ({ useWebSocket: () => ({ followToken: vi.fn() }) }))
vi.mock('../../src/composables/useBuildInfo', async () => {
  const { ref } = await import('vue')
  const info = ref({ version: 'test', help: { docs_qa: true, bug_reporting: true } })
  return { useBuildInfo: () => ({ info, load: async () => info.value }) }
})

import App from '../../src/App.vue'
import { routes } from '../../src/router'
import { useAuthStore } from '../../src/stores/auth'
import { useEnterpriseStore } from '../../src/stores/enterprise'

const LAUNCHER = '[aria-label="Open help chat"]'
const PANEL = '[role="dialog"][aria-label="Help chat"]'
const Blank = { render: () => h('div') }

let wrapper
beforeEach(() => {
  localStorage.clear()
  window.matchMedia = vi.fn().mockImplementation((query) => ({
    matches: false, media: query, addEventListener: vi.fn(), removeEventListener: vi.fn(),
  }))
})
afterEach(() => wrapper?.unmount())

async function mountApp(start) {
  // the real path and meta; the capability guard (beforeEnter) is not what is under test
  const real = (name) => { const r = routes.find((x) => x.name === name); return { path: r.path, name: r.name, component: Blank, meta: r.meta } }
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [real('AgentDetail'), real('AgentBrainOrb')],
  })
  await router.push(start)
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().isAuthenticated = true
  useAuthStore().profileVerified = true
  useAuthStore().user = { role: 'user' }
  useEnterpriseStore().featureFlagsLoaded = true
  wrapper = mount(App, { global: { plugins: [router, pinia] }, attachTo: document.body })
  await flushPromises()
  const go = async (to) => { await router.push(to); await flushPromises() }
  return { go }
}

describe('#5071 help launcher on the Brain Orb page', () => {
  it('is not drawn over the orb', async () => {
    await mountApp('/agents/alpha/brain')
    expect(wrapper.find(LAUNCHER).exists()).toBe(false)
  })

  it('comes back on the agent page', async () => {
    const { go } = await mountApp('/agents/alpha/brain')
    await go('/agents/alpha')
    expect(wrapper.find(LAUNCHER).exists()).toBe(true)
  })

  it('an open help conversation survives a move to the orb', async () => {
    const { go } = await mountApp('/agents/alpha')
    await wrapper.get(LAUNCHER).trigger('click')
    await flushPromises()
    await go('/agents/alpha/brain')
    expect(wrapper.find(PANEL).exists()).toBe(true)
  })
})
