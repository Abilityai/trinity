// @vitest-environment jsdom
/**
 * trinity-enterprise#1549 review (trinity#5252, must-fix 8): the approval card
 * says what approving releases in THIS run's version. The run page's step list
 * is read from the workflow's current version (stores/workflows.js run reader),
 * so a v1 run waiting before "Mail every customer" (cannot be undone) read
 * "Save to drafts runs next", with no warning, once v2 was active. The run's
 * own `decision.text` is built from the run's version; it is the visible line.
 * The reader is the real one: only the HTTP answers are mocked.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises, RouterLinkStub } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { reactive } from 'vue'

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
vi.mock('axios', () => {
  const inst = {
    get: (...a) => http.get(...a),
    post: (...a) => http.post(...a),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    defaults: { headers: { common: {} } },
  }
  return { default: { ...inst, create: () => inst } }
})
globalThis.ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} }
const route = reactive({ params: { slug: 'notify', runNo: '3' } })
vi.mock('vue-router', async (orig) => ({ ...(await orig()), useRoute: () => route }))

import WorkflowRun from '../../src/views/enterprise/workflows/WorkflowRun.vue'
import { setReader } from '../../src/stores/workflows'

const stubs = { NavBar: true, 'router-link': RouterLinkStub, RouterLink: RouterLinkStub }
const B = '/api/enterprise/workflows'
const V1_TEXT = 'Approving lets Mail every customer run; Mail every customer cannot be undone. Rejecting ends the run; it cannot be resumed.'

// The run, on version 1: draft → approve → mail (cannot be undone).
const RUN_V1 = {
  id: 'run-3', run_no: 3, label: 'Run 3', state: 'running', state_text: 'Waiting for approval', workflow: { slug: 'notify', name: 'Notify' },
  steps: [
    { station_key: 'draft', state: 'accepted' },
    { station_key: 'approve', state: 'awaiting_approval' },
  ],
  page_steps: [
    { key: 'draft', name: 'Draft', who: 'ruby', kind: 'ai', kind_label: 'AI', state: 'accepted', state_text: 'Done' },
    { key: 'approve', name: 'Approve', who: 'The primary of ruby', kind: 'person', kind_label: 'Person', state: 'awaiting_approval', state_text: 'Waiting for a person' },
    { key: 'mail', name: 'Mail every customer', who: 'ruby', kind: 'ai', kind_label: 'AI', state: 'pending', state_text: 'Not started' },
  ],
  header: {},
  waits_for: { kind: 'person', keys: ['approve'], people_email: ['dana@example.com'], text: 'Waiting for the primary of ruby to approve or reject Approve.' },
  may: { approve: true, reject: true, retry: false, cancel: true },
  may_text: { approve: 'You may approve Approve.', reject: 'You may reject Approve; the run ends and cannot be resumed.' },
  stop_line: null,
  decision: {
    key: 'approve', title: 'Decide: Approve', text: V1_TEXT, may_decide: true, may_approve: true, may_reject: true, why_not_text: null, waits_for_text: null,
    // The server's list, from the run's own version (abilityai/trinity-enterprise#1549).
    next_steps: [{ key: 'mail', name: 'Mail every customer', irreversible: true }],
  },
}
// The workflow now, on version 2: the step after the approval is "Save to drafts".
const OVERVIEW_V2 = {
  id: 'wf-n', slug: 'notify', name: 'Notify', version_no: 2,
  steps: [
    { key: 'draft', name: 'Draft', agent: 'ruby', kind: 'ai', kind_label: 'AI', after: [] },
    { key: 'approve', name: 'Approve', agent: 'ruby', kind: 'person', kind_label: 'Person', after: ['draft'] },
    { key: 'save', name: 'Save to drafts', agent: 'ruby', kind: 'ai', kind_label: 'AI', after: ['approve'], irreversible: false },
  ],
}

beforeEach(() => {
  setActivePinia(createPinia())
  setReader(null)
  http.get.mockReset()
  http.get.mockImplementation(async (url) => {
    if (url === `${B}/by-slug/notify/runs/3`) return { data: RUN_V1 }
    if (url === `${B}/by-slug/notify`) return { data: OVERVIEW_V2 }
    if (url.endsWith('/events')) return { data: { events: [], total: 0, latest: 8 } }
    return { data: {} }
  })
})

const visible = (el) => !el.classes().includes('sr-only') && !el.element.closest('.sr-only')

describe('the approval card names what approving releases in the run\'s own version (trinity#5252 must-fix 8)', () => {
  it('a v1 run waiting before "Mail every customer" says so, and never names the current version\'s next step', async () => {
    const w = mount(WorkflowRun, { global: { stubs } })
    await flushPromises()
    const card = w.get('[data-testid="run-waiting-on-you"]')
    expect(card.text()).not.toContain('Save to drafts')
    const line = card.findAll('p, span').filter((e) => e.text() === V1_TEXT && visible(e))
    expect(line.length).toBeGreaterThan(0)
  })

  it('marks each next step of the run\'s own version that cannot be undone, visibly, from decision.next_steps', async () => {
    const w = mount(WorkflowRun, { global: { stubs } })
    await flushPromises()
    const card = w.get('[data-testid="run-waiting-on-you"]')
    const marks = card.findAll('[data-testid="run-decision-next-step"]').filter(visible)
    expect(marks.map((m) => m.get('[data-testid="run-decision-next-step-name"]').text())).toEqual(['Mail every customer'])
    const undo = card.findAll('[data-testid="run-decision-cannot-undo"]').filter(visible)
    expect(undo.length).toBe(1)
    expect(undo[0].text()).toBe('Cannot be undone')
    expect(undo[0].element.closest('[data-testid="run-decision-next-step"]')).not.toBeNull()
  })

  it('draws no "cannot be undone" mark when the run\'s next step can be undone', async () => {
    const reversible = { ...RUN_V1, decision: { ...RUN_V1.decision, next_steps: [{ key: 'mail', name: 'Mail every customer', irreversible: false }] } }
    http.get.mockImplementation(async (url) => {
      if (url === `${B}/by-slug/notify/runs/3`) return { data: reversible }
      if (url === `${B}/by-slug/notify`) return { data: OVERVIEW_V2 }
      if (url.endsWith('/events')) return { data: { events: [], total: 0, latest: 8 } }
      return { data: {} }
    })
    const w = mount(WorkflowRun, { global: { stubs } })
    await flushPromises()
    const card = w.get('[data-testid="run-waiting-on-you"]')
    expect(card.findAll('[data-testid="run-decision-next-step"]').map((m) => m.get('[data-testid="run-decision-next-step-name"]').text())).toEqual(['Mail every customer'])
    expect(card.findAll('[data-testid="run-decision-cannot-undo"]').length).toBe(0)
  })
})
