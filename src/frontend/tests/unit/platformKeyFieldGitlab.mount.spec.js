// @vitest-environment jsdom
/**
 * The GitLab token field (skills-library sources on gitlab.com).
 *
 * Same field as the other platform keys, with one difference that must be
 * honest on screen: GitLab offers no endpoint a read-only token may call, so
 * there is no live check. "Save" format-checks, stores through
 * PUT /api/settings/api-keys/gitlab, never calls a /test route, clears the
 * input (write-only) and says the token was not checked live.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

let keys
const calls = []

vi.mock('@/api', () => ({
  default: {
    get: vi.fn(async (url) => {
      calls.push(['GET', url])
      if (url === '/api/settings/api-keys') return { data: keys }
      return { data: {} }
    }),
    post: vi.fn(async (url, body) => { calls.push(['POST', url, body]); return { data: { valid: true } } }),
    put: vi.fn(async (url, body) => {
      calls.push(['PUT', url, body])
      keys = { ...keys, gitlab: { configured: true, masked: '...1234', source: 'settings' } }
      return { data: { success: true, masked: '...1234' } }
    }),
    delete: vi.fn(async (url) => {
      calls.push(['DELETE', url])
      keys = { ...keys, gitlab: { configured: false, masked: null, source: null } }
      return { data: { success: true, deleted: true } }
    }),
  },
}))

import PlatformKeyField from '@/components/settings/PlatformKeyField.vue'

const TOKEN = 'glpat-placeholder-1234'

async function field() {
  const wrapper = mount(PlatformKeyField, { props: { provider: 'gitlab' } })
  await flushPromises()
  return wrapper
}
const input = (w) => w.find('[data-testid="platform-key-gitlab-input"] input, input[data-testid="platform-key-gitlab-input"]')

beforeEach(() => {
  setActivePinia(createPinia())
  calls.length = 0
  keys = { gitlab: { configured: false, masked: null, source: null } }
})

describe('the GitLab token field', () => {
  it('renders masked and unset, offering Save rather than Check & save', async () => {
    const w = await field()
    expect(input(w).attributes('type')).toBe('password')
    expect(w.find('[data-testid="platform-key-gitlab-status"]').text()).toMatch(/^Not set\./)
    expect(w.find('[data-testid="platform-key-gitlab-save"]').text()).toBe('Save')
  })

  it('saves without a live test, clears the input and says so', async () => {
    const w = await field()
    await input(w).setValue(TOKEN)
    await w.find('form').trigger('submit')
    await flushPromises()
    expect(calls.some(([m, u]) => m === 'POST' && u.includes('/test'))).toBe(false)
    expect(calls).toContainEqual(['PUT', '/api/settings/api-keys/gitlab', { api_key: TOKEN }])
    expect(input(w).element.value).toBe('')
    expect(w.text()).not.toContain(TOKEN)
    expect(w.text()).toMatch(/without a live check/)
    expect(w.find('[data-testid="platform-key-gitlab-status"]').text()).toMatch(/Configured \(\.\.\.1234\)/)
  })

  it('refuses a malformed token client-side and stores nothing', async () => {
    const w = await field()
    await input(w).setValue('glpat-has space')
    await w.find('form').trigger('submit')
    await flushPromises()
    expect(calls.some(([m]) => m === 'PUT')).toBe(false)
    expect(w.text()).toMatch(/no spaces/)
  })

  it('removes a token saved in Settings', async () => {
    keys = { gitlab: { configured: true, masked: '...1234', source: 'settings' } }
    const w = await field()
    await w.find('[data-testid="platform-key-gitlab-remove"]').trigger('click')
    await flushPromises()
    expect(calls).toContainEqual(['DELETE', '/api/settings/api-keys/gitlab'])
    expect(w.find('[data-testid="platform-key-gitlab-status"]').text()).toMatch(/^Not set\./)
  })
})
