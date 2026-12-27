// @vitest-environment jsdom
/**
 * ADDON-001 — the add-on components, mounted: the settings form opens
 * pre-filled and pre-checks values, a panel draws its blocks (and says when it
 * failed), a danger action needs its confirm text typed, and Settings › Add-ons
 * names a refused manifest.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

vi.hoisted(() => {
  // uPlot (behind the canvas chart leaf) reads matchMedia at import time.
  globalThis.matchMedia = () => ({
    matches: false, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {},
  })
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
import AddonSettingsForm from '@/components/addons/AddonSettingsForm.vue'
import AddonPanel from '@/components/addons/AddonPanel.vue'
import AddonActions from '@/components/addons/AddonActions.vue'
import AddonsPanel from '@/components/settings/AddonsPanel.vue'

const SCHEMA = {
  type: 'object',
  properties: {
    egress_mode: { type: 'string', enum: ['enforce', 'observe'], title: 'Egress mode' },
    attest_interval: { type: 'integer', minimum: 15, maximum: 1440, title: 'Attest every (minutes)' },
    gateway_writes: { type: 'boolean', title: 'Gateway writes' },
  },
  required: [],
}

function withPinia(component, props, extra = {}) {
  const pinia = createPinia()
  setActivePinia(pinia)
  return mount(component, {
    props,
    attachTo: document.body,
    global: { plugins: [pinia], stubs: { 'router-link': { template: '<a><slot /></a>' }, ...(extra.stubs || {}) } },
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  document.body.innerHTML = ''
})

describe('AddonSettingsForm', () => {
  it('opens pre-filled with what the add-on reports', async () => {
    api.get.mockResolvedValue({ data: { schema: SCHEMA, values: { egress_mode: 'observe', attest_interval: 60, gateway_writes: true } } })
    const w = withPinia(AddonSettingsForm, { addonId: 'host-guard' })
    await flushPromises()
    expect(api.get).toHaveBeenCalledWith('/api/addons/host-guard/settings')
    expect(w.find('select').element.value).toBe('observe')
    expect(w.find('input[type="number"]').element.value).toBe('60')
    expect(w.find('[data-testid="addon-settings-save"]').attributes('disabled')).toBeDefined()
  })

  it('names a bad value and will not send it', async () => {
    api.get.mockResolvedValue({ data: { schema: SCHEMA, values: { egress_mode: 'enforce', attest_interval: 60 } } })
    const w = withPinia(AddonSettingsForm, { addonId: 'host-guard' })
    await flushPromises()
    await w.find('input[type="number"]').setValue('3')
    expect(w.text()).toContain('At least 15.')
    expect(w.find('[data-testid="addon-settings-save"]').attributes('disabled')).toBeDefined()
    await w.find('form').trigger('submit')
    expect(api.put).not.toHaveBeenCalled()
  })

  it('saves only the changed keys and reports the add-on note', async () => {
    api.get.mockResolvedValue({ data: { schema: SCHEMA, values: { egress_mode: 'enforce', attest_interval: 60, gateway_writes: true } } })
    api.put.mockResolvedValue({ data: { schema: SCHEMA, values: { egress_mode: 'observe', attest_interval: 60, gateway_writes: true }, note: 'Applied by the host within a minute.' } })
    const w = withPinia(AddonSettingsForm, { addonId: 'host-guard' })
    await flushPromises()
    await w.find('select').setValue('observe')
    await w.find('form').trigger('submit')
    await flushPromises()
    expect(api.put).toHaveBeenCalledWith('/api/addons/host-guard/settings', { values: { egress_mode: 'observe' } })
    expect(w.find('[data-testid="addon-settings-saved"]').text()).toContain('Applied by the host')
  })

  it('shows a refused save next to the control', async () => {
    api.get.mockResolvedValue({ data: { schema: SCHEMA, values: { egress_mode: 'enforce' } } })
    api.put.mockRejectedValue({ response: { data: { detail: 'the add-on refused it: busy' } } })
    const w = withPinia(AddonSettingsForm, { addonId: 'host-guard' })
    await flushPromises()
    await w.find('select').setValue('observe')
    await w.find('form').trigger('submit')
    await flushPromises()
    expect(w.text()).toContain('The add-on did not save these settings.')
  })
})

describe('AddonPanel', () => {
  const panel = { id: 'overview', title: 'Overview', refresh_seconds: 0 }

  it('draws the blocks the add-on returned', async () => {
    api.get.mockResolvedValue({ data: { blocks: [{ id: 'k', kind: 'kpi', payload: { tiles: [{ label: 'Attestation', value: 'PASS' }] } }], updated_at: '2026-12-05T10:00:00Z' } })
    const w = withPinia(AddonPanel, { addonId: 'host-guard', panel })
    expect(w.find('[data-testid="addon-panel-loading"]').exists()).toBe(true)
    await flushPromises()
    expect(api.get).toHaveBeenCalledWith('/api/addons/host-guard/panels/overview')
    expect(w.find('[data-canvas-kind="kpi"]').exists()).toBe(true)
    expect(w.text()).toContain('Attestation')
  })

  it('a failed first load is a failure, not an empty panel', async () => {
    api.get.mockRejectedValue({ response: { data: { detail: 'cannot reach the add-on (ConnectError)' } } })
    const w = withPinia(AddonPanel, { addonId: 'host-guard', panel })
    await flushPromises()
    expect(w.text()).toContain("Couldn't load Overview")
    expect(w.find('[data-testid="addon-panel-empty"]').exists()).toBe(false)
  })

  it('a failed refresh keeps the last answer and says so', async () => {
    api.get.mockResolvedValueOnce({ data: { blocks: [{ kind: 'markdown', payload: { markdown: 'all good' } }] } })
    const w = withPinia(AddonPanel, { addonId: 'host-guard', panel })
    await flushPromises()
    api.get.mockRejectedValueOnce({ response: { data: { detail: 'timeout' } } })
    await w.findAll('button').find((b) => b.text().includes('Refresh')).trigger('click')
    await flushPromises()
    expect(w.text()).toContain('all good')
    expect(w.find('[data-testid="addon-panel-stale"]').exists()).toBe(true)
  })
})

describe('AddonActions', () => {
  const actions = [
    { id: 'refresh', label: 'Re-run attestation', danger: false },
    { id: 'panic', label: 'Panic', description: 'Stops every agent.', danger: true, confirm_text: 'panic' },
  ]

  it('runs a plain action straight away', async () => {
    api.post.mockResolvedValue({ data: { ok: true, message: 'Queued.' } })
    const w = withPinia(AddonActions, { addonId: 'host-guard', actions })
    await w.find('[data-testid="addon-action-refresh"]').trigger('click')
    await flushPromises()
    expect(api.post).toHaveBeenCalledWith('/api/addons/host-guard/actions/refresh', {})
    expect(w.find('[data-testid="addon-action-result-refresh"]').text()).toBe('Queued.')
  })

  it('a danger action waits for its confirm text to be typed', async () => {
    api.post.mockResolvedValue({ data: { ok: true, message: 'Panic requested.' } })
    const w = withPinia(AddonActions, { addonId: 'host-guard', actions })
    await w.find('[data-testid="addon-action-panic"]').trigger('click')
    await flushPromises()
    expect(api.post).not.toHaveBeenCalled()
    const run = document.querySelector('[data-testid="addon-confirm-run"]')
    expect(run.disabled).toBe(true)
    const input = document.querySelector('#addon-confirm-input-host-guard')
    input.value = 'PANIC'
    input.dispatchEvent(new Event('input'))
    await flushPromises()
    expect(run.disabled).toBe(true)
    input.value = 'panic'
    input.dispatchEvent(new Event('input'))
    await flushPromises()
    expect(run.disabled).toBe(false)
    run.closest('form').dispatchEvent(new Event('submit', { cancelable: true }))
    await flushPromises()
    expect(api.post).toHaveBeenCalledWith('/api/addons/host-guard/actions/panic', { confirm: 'panic' })
  })
})

describe('Settings › Add-ons', () => {
  it('lists installed add-ons and names a refused manifest', async () => {
    api.get.mockImplementation((url) => {
      if (url === '/api/addons') {
        return Promise.resolve({ data: {
          addons: [{ id: 'host-guard', name: 'Host Guard', version: '0.4.0', description: 'Controls.', icon: 'shield', nav: { label: 'Host Guard' }, panels: [{ id: 'overview', title: 'Overview' }], has_settings: true, actions: [] }],
          errors: [{ file: 'broken.json', error: 'base_url: host must be a single-label Docker service name' }],
        } })
      }
      return Promise.resolve({ data: { schema: SCHEMA, values: {} } })
    })
    const w = withPinia(AddonsPanel, {})
    await flushPromises()
    expect(w.find('[data-testid="addon-row-host-guard"]').text()).toContain('Host Guard')
    expect(w.find('[data-testid="addon-refused-broken.json"]').text()).toContain('single-label')
    // The first add-on with settings opens its form.
    expect(w.find('[data-testid="addon-settings-host-guard"]').exists()).toBe(true)
  })
})
