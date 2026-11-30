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

const lineText = () => w.find('[data-testid="watch-report-line"]').text().replace(/\s+/g, ' ')
const panelText = () => w.text().replace(/\s+/g, ' ')

describe('health report line next to usage sharing', () => {
  it('while sending: says reports continue, names the receiver, what they hold and how to stop them', async () => {
    await render({ offered: true, sending: true, receiver: 'https://gateway.example',
      report: { v: 1, agents: [{ name: 'issue-digest', state: 'running' }] } })
    const text = lineText()
    expect(text).toMatch(/sent to https:\/\/gateway\.example/)
    expect(text).toMatch(/continue when usage sharing is off/i)
    expect(text).toMatch(/states, counts, the names of your agents and the IDs of their schedules/i)
    expect(text).not.toMatch(/names of your agents and schedules/i)
    expect(text).toMatch(/no conversation text, file content or secret values/i)
    expect(text).toMatch(/DO_NOT_TRACK/)
    const details = w.find('[data-testid="watch-report-contents"]')
    expect(details.find('summary').text()).toMatch(/Show what the report contains/)
    expect(details.find('pre').text()).toContain('"issue-digest"')
  })

  it('while not sending: never says reports continue, and still names where they would go', async () => {
    await render({ offered: true, sending: false, receiver: 'https://gateway.example', report: { v: 1, agents: [] } })
    const text = lineText()
    expect(text).not.toMatch(/continue/i)
    expect(text).toMatch(/not being sent/i)
    expect(text).toMatch(/https:\/\/gateway\.example/)
  })

  it.each([['"unknown"', 'unknown'], ['a missing value', undefined]])(
    'when sending cannot be known (%s): says so, claims neither sending nor not sending', async (_l, sending) => {
      await render({ offered: true, sending, receiver: 'https://gateway.example', report: { v: 1, agents: [] } })
      const text = lineText()
      expect(text).toMatch(/can't tell right now whether health reports to your assistant are being sent/i)
      expect(text).not.toMatch(/are sent to|not being sent/i)
      expect(text).toMatch(/If they are, they go to https:\/\/gateway\.example/)
      expect(text).toMatch(/the IDs of their schedules/)
    })

  it('an unrecorded receiver is named as the panel names one, never "null"', async () => {
    await render({ offered: true, sending: true, receiver: null, report: null })
    expect(lineText()).toMatch(/sent to an unknown receiver/)
    const shown = w.find('[data-testid="watch-report-contents"] pre').text()
    expect(shown).not.toMatch(/null|undefined/)
    expect(shown).toMatch(/could not be built/i)
    expect(panelText()).not.toMatch(/\bnull\b|undefined/)
  })

  it('with usage sharing off, the panel never says nothing leaves the box or that there is no egress', async () => {
    await render({ offered: true, sending: true, receiver: 'https://gateway.example', report: { v: 1, agents: [] } })
    const text = panelText()
    expect(text).toMatch(/Currently off/)
    expect(text).not.toMatch(/no egress|nothing leaves the box|egress stops/i)
  })

  it('the disabled-by-configuration banner does not claim nothing leaves the box', async () => {
    api.get.mockImplementation(async (url) => (url === REPORT
      ? { data: { offered: true, sending: true, receiver: 'https://gateway.example', report: { v: 1, agents: [] } } }
      : { data: { enabled: false, hard_disabled: true, recent_sends: [] } }))
    w = mount(TelemetrySharingPanel, { attachTo: document.body })
    await flushPromises()
    const text = panelText()
    expect(text).toMatch(/Sharing is disabled by configuration/)
    expect(text).not.toMatch(/nothing leaves the box|no egress/i)
    expect(text).toMatch(/no usage data is sent/i)
  })

  it.each([
    ['not offered', { offered: false, sending: false, report: null, receiver: null }],
    ['a failed read', Object.assign(new Error('x'), { response: { status: 404 } })],
  ])('shows nothing new for %s', async (_label, report) => {
    await render(report)
    expect(w.find('[data-testid="watch-report-line"]').exists()).toBe(false)
    expect(w.text()).not.toMatch(/Show what the report contains/)
  })
})
