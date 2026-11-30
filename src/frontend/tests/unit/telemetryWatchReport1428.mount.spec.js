// @vitest-environment jsdom
/**
 * Settings → Usage sharing: what the health report to your assistant holds
 * (abilityai/trinity-enterprise#1428), mounted. Shown only when the instance
 * says the report is offered; any failure shows nothing new.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() }))
vi.mock('@/api', () => ({ default: api }))

import TelemetrySharingPanel from '@/components/settings/TelemetrySharingPanel.vue'

const REPORT = '/api/enterprise/assistant/watch/report'
let w
async function render(report) {
  api.get.mockImplementation(async (url) => {
    if (url === REPORT) {
      if (report instanceof Error) throw report
      return { data: report }
    }
    return { data: { enabled: false, recent_sends: [] } }
  })
  w = mount(TelemetrySharingPanel, { attachTo: document.body })
  await flushPromises()
  return w
}

beforeEach(() => { setActivePinia(createPinia()); vi.clearAllMocks() })
afterEach(() => { w?.unmount(); w = null; document.body.innerHTML = '' })

describe('health report line next to usage sharing', () => {
  it('says plainly what continues, what it holds and how to stop it, and shows the report', async () => {
    await render({ offered: true, sending: true, report: { v: 1, agents: [{ name: 'issue-digest', state: 'running' }] } })
    const line = w.find('[data-testid="watch-report-line"]')
    expect(line.exists()).toBe(true)
    const text = line.text().replace(/\s+/g, ' ')
    expect(text).toMatch(/continue when usage sharing is off/i)
    expect(text).toMatch(/states and counts only/i)
    expect(text).toMatch(/no conversation text, file content or secret values/i)
    expect(text).toMatch(/DO_NOT_TRACK/)
    const details = w.find('[data-testid="watch-report-contents"]')
    expect(details.find('summary').text()).toMatch(/Show what the report contains/)
    expect(details.find('pre').text()).toContain('"issue-digest"')
  })

  it.each([
    ['not offered', { offered: false, sending: false, report: null }],
    ['a failed read', Object.assign(new Error('x'), { response: { status: 404 } })],
  ])('shows nothing new for %s', async (_label, report) => {
    await render(report)
    expect(w.find('[data-testid="watch-report-line"]').exists()).toBe(false)
    expect(w.text()).not.toMatch(/Show what the report contains/)
  })
})
