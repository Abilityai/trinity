// @vitest-environment jsdom
/**
 * NAV-SUBTITLE-001 — the Settings field for the navbar subtitle, mounted.
 * It opens pre-filled with the value in force, enforces the 40-character cap
 * in the input, saves through the dedicated route, updates the bar live (the
 * auth store), and shows a refused save next to the control.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

vi.hoisted(() => {
  const store = new Map()
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true,
    value: {
      getItem: (k) => (store.has(k) ? store.get(k) : null),
      setItem: (k, v) => store.set(k, String(v)),
      removeItem: (k) => store.delete(k),
      clear: () => store.clear(),
    },
  })
})
vi.mock('@/api', () => ({ default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() } }))

import api from '@/api'
import NavSubtitlePanel from '@/components/settings/NavSubtitlePanel.vue'
import { useAuthStore } from '@/stores/auth'

let auth

function mountPanel(current = 'with Acme') {
  const pinia = createPinia()
  setActivePinia(pinia)
  auth = useAuthStore()
  auth.navSubtitle = current
  return mount(NavSubtitlePanel, { global: { plugins: [pinia] } })
}

beforeEach(() => { vi.clearAllMocks() })

describe('Navbar subtitle field', () => {
  it('opens pre-filled with the value in force', async () => {
    const w = mountPanel('with Acme')
    await flushPromises()
    expect(w.find('[data-testid="nav-subtitle-input"]').element.value).toBe('with Acme')
  })

  it('caps the input at 40 characters and counts them', async () => {
    const w = mountPanel('')
    const input = w.find('[data-testid="nav-subtitle-input"]')
    expect(input.attributes('maxlength')).toBe('40')
    await input.setValue('with Acme')
    expect(w.find('[data-testid="nav-subtitle-count"]').text()).toContain('9/40')
  })

  it('refuses a too-long value before sending it', async () => {
    const w = mountPanel('')
    // maxlength stops typing, not a programmatic or pasted value
    await w.find('[data-testid="nav-subtitle-input"]').setValue('a'.repeat(41))
    expect(w.find('[data-testid="nav-subtitle-save"]').attributes('disabled')).toBeDefined()
    expect(api.put).not.toHaveBeenCalled()
  })

  it('saves through the dedicated route and updates the bar live', async () => {
    const w = mountPanel('')
    api.put.mockResolvedValue({ data: { nav_subtitle: 'with Acme', source: 'setting', max_length: 40 } })
    await w.find('[data-testid="nav-subtitle-input"]').setValue('  with Acme ')
    await w.find('[data-testid="nav-subtitle-save"]').trigger('click')
    await flushPromises()
    expect(api.put).toHaveBeenCalledWith('/api/settings/nav-subtitle', { value: 'with Acme' })
    expect(auth.navSubtitle).toBe('with Acme')
  })

  it('clearing falls back to the server default and says so', async () => {
    const w = mountPanel('with Globex')
    api.put.mockResolvedValue({ data: { nav_subtitle: 'with Acme', source: 'env', max_length: 40 } })
    await w.find('[data-testid="nav-subtitle-input"]').setValue('')
    await w.find('[data-testid="nav-subtitle-save"]').trigger('click')
    await flushPromises()
    expect(api.put).toHaveBeenCalledWith('/api/settings/nav-subtitle', { value: '' })
    expect(auth.navSubtitle).toBe('with Acme')
    expect(w.find('[data-testid="nav-subtitle-input"]').element.value).toBe('with Acme')
    expect(w.text()).toMatch(/server default/i)
  })

  it('shows a refused save next to the control and keeps the bar unchanged', async () => {
    const w = mountPanel('with Acme')
    api.put.mockRejectedValue({ response: { status: 422, data: { detail: 'The navbar subtitle must be a single line of plain text' } } })
    await w.find('[data-testid="nav-subtitle-input"]').setValue('with Globex')
    await w.find('[data-testid="nav-subtitle-save"]').trigger('click')
    await flushPromises()
    expect(w.find('[data-testid="nav-subtitle-error"]').text()).toContain('single line of plain text')
    expect(auth.navSubtitle).toBe('with Acme')
  })
})
