// @vitest-environment jsdom
/**
 * #4962 — the platform-alert re-notify window is Settings-surfaced beside the
 * operator-queue aging bound: read from and written to the admin-gated
 * ops-config endpoint through the shared api client, 0 turns it off.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

vi.mock('../../src/api', () => {
  const inst = { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() }
  return { default: inst }
})
import api from '../../src/api'
import PlatformAlertRenotifySetting from '../../src/components/settings/PlatformAlertRenotifySetting.vue'

const KEY = 'platform_alert_renotify_hours'
const payload = (value) => ({ settings: { [KEY]: { value, default: '6', description: '', is_default: value === '6' } } })

describe('PlatformAlertRenotifySetting (mounted)', () => {
  beforeEach(() => { api.get.mockReset(); api.put.mockReset() })

  it('loads the stored window into the field', async () => {
    api.get.mockResolvedValueOnce({ data: payload('12') })
    const w = mount(PlatformAlertRenotifySetting)
    await flushPromises()
    expect(api.get).toHaveBeenCalledWith('/api/settings/ops/config')
    expect(w.find('input').element.value).toBe('12')
  })

  it('shows the default when nothing is stored', async () => {
    api.get.mockResolvedValueOnce({ data: { settings: {} } })
    const w = mount(PlatformAlertRenotifySetting)
    await flushPromises()
    expect(w.find('input').element.value).toBe('6')
  })

  it('0 is saved as off through the shared client', async () => {
    api.get.mockResolvedValueOnce({ data: payload('6') })
    api.put.mockResolvedValueOnce({ data: {} })
    const w = mount(PlatformAlertRenotifySetting)
    await flushPromises()
    await w.find('input').setValue('0')
    await flushPromises()
    expect(api.put).toHaveBeenCalledTimes(1)
    expect(api.put).toHaveBeenCalledWith('/api/settings/ops/config', { settings: { [KEY]: '0' } })
  })

  it('a refused write names the problem beside the field and keeps the control usable', async () => {
    api.get.mockResolvedValueOnce({ data: payload('6') })
    api.put.mockRejectedValueOnce({ response: { status: 422, data: { detail: `${KEY} must be <= 8760 (got 99999)` } } })
    const w = mount(PlatformAlertRenotifySetting)
    await flushPromises()
    const input = w.find('input')
    await input.setValue('99999')
    await flushPromises()
    expect(w.text()).toContain('must be <= 8760')
    expect(input.element.disabled).toBe(false)
  })
})
