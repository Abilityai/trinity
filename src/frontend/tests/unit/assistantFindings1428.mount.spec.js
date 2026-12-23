// @vitest-environment jsdom
/**
 * Findings in the assistant panel (abilityai/trinity-enterprise#1428), mounted.
 *
 * What Trinity noticed about this instance is shown as plain text. Not offered:
 * nothing at all. Unreadable: said so, never "all good". A proposed change is
 * checked against the fleet the panel sees; one naming anything else shows no
 * card, and a valid one changes nothing until the person confirms it.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() }))
vi.mock('@/api', () => ({ default: api }))

import AssistantFindings from '@/components/assistant/AssistantFindings.vue'

const FINDINGS = '/api/enterprise/assistant/watch/findings'
const FLEET = [{ name: 'issue-digest', schedules: [{ id: 's1', name: 'Mondays', enabled: true }] }]
const finding = (over = {}) => ({
  id: 'f1', kind: 'schedule_failing', severity: 'warning',
  title: 'A schedule keeps failing', body: 'Mondays failed 3 times.', proposal: null,
  opened_at: '2026-11-30T08:00:00Z', last_seen_at: '2026-11-30T09:00:00Z', ...over,
})

let w
let answer
let scheduleEnabled
async function render(data) {
  answer = data
  w = mount(AssistantFindings, { props: { fleet: FLEET }, attachTo: document.body })
  await flushPromises()
  return w
}
const posted = (pred) => api.post.mock.calls.filter(([url]) => pred(url))

beforeEach(() => {
  setActivePinia(createPinia())
  vi.clearAllMocks()
  scheduleEnabled = true
  api.get.mockImplementation(async (url) => {
    if (url === FINDINGS) return { data: answer }
    if (url === '/api/agents/issue-digest/schedules') return { data: [{ id: 's1', enabled: scheduleEnabled }] }
    return { data: {} }
  })
  api.post.mockImplementation(async (url) => {
    if (url.endsWith('/schedules/s1/disable')) { scheduleEnabled = false; return { data: {} } }
    if (url.endsWith('/dismiss')) return { data: { id: 'f1', state: 'dismissed' } }
    if (url.endsWith('/outcome')) return { data: { id: 'f1', recorded: true } }
    return { data: {} }
  })
})
afterEach(() => { w?.unmount(); w = null; document.body.innerHTML = '' })

describe('assistant findings', () => {
  it('renders nothing when findings are not offered', async () => {
    await render({ offered: false })
    expect(w.find('[data-testid="assistant-findings"]').exists()).toBe(false)
    expect(w.text()).toBe('')
  })

  it('says findings are unavailable, never that all is well, when they cannot be read', async () => {
    await render({ offered: true, available: false })
    const text = w.text()
    expect(text).toMatch(/Findings are unavailable right now/)
    expect(text).not.toMatch(/all good|nothing to report|all clear/i)
  })

  it('renders a finding as plain text: markup and addresses are not elements or links', async () => {
    await render({ offered: true, available: true, findings: [finding({ title: 'Look <b>here</b>', body: 'See https://example.com/x now' })] })
    const box = w.find('[data-testid="assistant-findings"]')
    expect(box.text()).toContain('Look <b>here</b>')
    expect(box.text()).toContain('See https://example.com/x now')
    expect(box.find('b').exists()).toBe(false)
    expect(box.find('a').exists()).toBe(false)
  })

  it('dismissing a finding posts it and takes it off the list', async () => {
    await render({ offered: true, available: true, findings: [finding()] })
    await w.find('[data-testid="finding-dismiss"]').trigger('click')
    await flushPromises()
    expect(posted((u) => u === `${FINDINGS}/f1/dismiss`)).toHaveLength(1)
    expect(w.text()).not.toContain('A schedule keeps failing')
  })

  it('a proposal naming an agent outside the fleet shows no card', async () => {
    await render({ offered: true, available: true, findings: [finding({ proposal: { action: 'schedule-off', agent: 'stranger', schedule_id: 's1' } })] })
    expect(w.text()).toContain('A schedule keeps failing')
    expect(w.find('[data-testid="finding-card"]').exists()).toBe(false)
  })

  it('a valid proposal shows the confirm card, changes nothing before the click, then records the outcome', async () => {
    await render({ offered: true, available: true, findings: [finding({ proposal: { action: 'schedule-off', agent: 'issue-digest', schedule_id: 's1' } })] })
    const card = w.find('[data-testid="finding-card"]')
    expect(card.exists()).toBe(true)
    expect(card.text()).toContain('Turn off the schedule "Mondays" for issue-digest')
    expect(posted((u) => u.includes('/schedules/'))).toHaveLength(0)
    expect(posted((u) => u.endsWith('/outcome'))).toHaveLength(0)

    await w.find('[data-testid="finding-confirm"]').trigger('click')
    await flushPromises()
    expect(posted((u) => u === '/api/agents/issue-digest/schedules/s1/disable')).toHaveLength(1)
    const outcome = posted((u) => u === `${FINDINGS}/f1/outcome`)
    expect(outcome).toHaveLength(1)
    expect(outcome[0][1]).toEqual({ outcome: 'confirmed' })
  })

  it('records a failed outcome when the change does not take', async () => {
    api.post.mockImplementation(async (url) => {
      if (url.endsWith('/schedules/s1/disable')) throw { response: { status: 403, data: { detail: 'No.' } } }
      return { data: {} }
    })
    await render({ offered: true, available: true, findings: [finding({ proposal: { action: 'schedule-off', agent: 'issue-digest', schedule_id: 's1' } })] })
    await w.find('[data-testid="finding-confirm"]').trigger('click')
    await flushPromises()
    expect(posted((u) => u === `${FINDINGS}/f1/outcome`)[0][1]).toEqual({ outcome: 'failed' })
  })
})
