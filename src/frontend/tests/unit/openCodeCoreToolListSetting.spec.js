// @vitest-environment jsdom
/**
 * trinity-enterprise#1859 — `opencode_core_tool_list` is Settings-surfaced
 * beside the SSH toggle, read from and written to the admin-gated ops-config
 * endpoint through the shared api client. It defaults ON, so an absent key
 * reads as on (the server default).
 */
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

vi.mock('../../src/api', () => {
  const inst = { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() }
  return { default: inst }
})
import api from '../../src/api'
import OpenCodeCoreToolListSetting from '../../src/components/settings/OpenCodeCoreToolListSetting.vue'

const KEY = 'opencode_core_tool_list'
const payload = (value) => ({ settings: { [KEY]: { value, default: 'true', description: '', is_default: value === 'true' } } })

describe('OpenCodeCoreToolListSetting (mounted)', () => {
  beforeEach(() => { api.get.mockReset(); api.put.mockReset() })

  const toggle = (w) => w.find('[data-testid="opencode-core-tools-toggle"]')

  it('renders the stored value', async () => {
    api.get.mockResolvedValueOnce({ data: payload('false') })
    const w = mount(OpenCodeCoreToolListSetting)
    await flushPromises()
    expect(api.get).toHaveBeenCalledWith('/api/settings/ops/config')
    expect(toggle(w).attributes('aria-checked')).toBe('false')
    expect(toggle(w).element.disabled).toBe(false)
  })

  it('an absent key renders ON, the server default', async () => {
    api.get.mockResolvedValueOnce({ data: { settings: {} } })
    const w = mount(OpenCodeCoreToolListSetting)
    await flushPromises()
    expect(toggle(w).attributes('aria-checked')).toBe('true')
  })

  it('a click writes the inverted value through the shared client', async () => {
    api.get.mockResolvedValueOnce({ data: payload('true') })
    api.put.mockResolvedValueOnce({ data: {} })
    const w = mount(OpenCodeCoreToolListSetting)
    await flushPromises()
    await toggle(w).trigger('click')
    await flushPromises()
    expect(api.put).toHaveBeenCalledTimes(1)
    expect(api.put).toHaveBeenCalledWith('/api/settings/ops/config', { settings: { [KEY]: 'false' } })
    expect(toggle(w).attributes('aria-checked')).toBe('false')
  })

  it('a refused write keeps the stored state and names the problem', async () => {
    api.get.mockResolvedValueOnce({ data: payload('true') })
    api.put.mockRejectedValueOnce({ response: { status: 422, data: { detail: 'opencode_core_tool_list must be true or false' } } })
    const w = mount(OpenCodeCoreToolListSetting)
    await flushPromises()
    await toggle(w).trigger('click')
    await flushPromises()
    expect(toggle(w).attributes('aria-checked')).toBe('true')
    expect(w.text()).toContain('must be true or false')
  })

  it('a failed read leaves the switch disabled rather than claiming a state', async () => {
    api.get.mockRejectedValueOnce(new Error('network'))
    const w = mount(OpenCodeCoreToolListSetting)
    await flushPromises()
    expect(toggle(w).element.disabled).toBe(true)
    expect(w.find('[data-testid="opencode-core-tools-error"]').exists()).toBe(true)
  })
})
