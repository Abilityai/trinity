// @vitest-environment jsdom
/**
 * Where Settings shows the claude.ai address (abilityai/trinity-enterprise#1753):
 * the real view, its children stubbed.
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, shallowMount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'

const answer = vi.hoisted(() => () => Promise.resolve({ data: {} }))
const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn(), defaults: { headers: { common: {} } }, interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } } }))
vi.mock('axios', () => ({ default: { ...http, create: () => http } }))
vi.mock('../../src/api', () => ({ default: http }))

import Settings from '../../src/views/Settings.vue'
import ClaudeAddressPanel from '../../src/components/settings/ClaudeAddressPanel.vue'
import { useAuthStore } from '../../src/stores/auth'
import { useEnterpriseStore } from '../../src/stores/enterprise'

let wrapper
afterEach(() => wrapper?.unmount())

async function shown({ role = 'admin', features = ['mcp_sign_in'], tab = 'mcp-keys' } = {}) {
  for (const verb of ['get', 'post', 'put', 'delete']) http[verb].mockImplementation(answer)
  const pinia = createPinia()
  setActivePinia(pinia)
  const auth = useAuthStore()
  auth.role = role
  auth.user = { role, email: 'ana@example.com' }
  const enterprise = useEnterpriseStore()
  enterprise.enterpriseFeatures = features
  for (const name of Object.keys(enterprise)) if (/^(fetch|load|ensure)/.test(name) && typeof enterprise[name] === 'function') enterprise[name] = async () => {}
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:all(.*)*', component: { template: '<i />' } }] })
  await router.push(`/settings?tab=${tab}`)
  wrapper = shallowMount(Settings, { global: { plugins: [pinia, router] } })
  await flushPromises()
  return wrapper.findComponent(ClaudeAddressPanel).exists()
}

describe('the address for Claude connectors in Settings', () => {
  it('is there for an administrator, on MCP Keys, where sign-in is part of the build', async () => {
    expect(await shown()).toBe(true)
  })
  it.each([[{ role: 'creator' }], [{ features: [] }], [{ tab: 'general' }]])('is not there otherwise: %j', async (who) => {
    expect(await shown(who)).toBe(false)
  })
})
