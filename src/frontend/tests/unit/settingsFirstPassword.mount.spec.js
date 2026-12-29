// @vitest-environment jsdom
/**
 * Which password panel Settings shows (#1930): the real view, its children
 * stubbed. An account with a password gets the change panel; the admin set up
 * without one (can_set_first_password) gets the same panel with `first`;
 * anyone else gets none.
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
import ChangePasswordPanel from '../../src/components/settings/ChangePasswordPanel.vue'
import { useAuthStore } from '../../src/stores/auth'
import { useEnterpriseStore } from '../../src/stores/enterprise'

let wrapper
afterEach(() => wrapper?.unmount())

async function panels(user) {
  for (const verb of ['get', 'post', 'put', 'delete']) http[verb].mockImplementation(answer)
  const pinia = createPinia()
  setActivePinia(pinia)
  const auth = useAuthStore()
  auth.role = 'admin'
  auth.user = { role: 'admin', email: 'ana@example.com', ...user }
  const enterprise = useEnterpriseStore()
  for (const name of Object.keys(enterprise)) if (/^(fetch|load|ensure)/.test(name) && typeof enterprise[name] === 'function') enterprise[name] = async () => {}
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:all(.*)*', component: { template: '<i />' } }] })
  await router.push('/settings?tab=general')
  wrapper = shallowMount(Settings, { global: { plugins: [pinia, router] } })
  await flushPromises()
  return wrapper.findAllComponents(ChangePasswordPanel)
}

describe('the password panel in Settings', () => {
  it('is the change panel for an account with a password', async () => {
    const found = await panels({ has_password: true, can_set_first_password: false })
    expect(found).toHaveLength(1)
    expect(found[0].props('first')).toBe(false)
  })
  it('is the panel with `first` for the admin set up without a password', async () => {
    const found = await panels({ has_password: false, can_set_first_password: true })
    expect(found).toHaveLength(1)
    expect(found[0].props('first')).toBe(true)
  })
  it('is not there for an account with neither', async () => {
    expect(await panels({ has_password: false, can_set_first_password: false })).toHaveLength(0)
  })
})
