// @vitest-environment jsdom
/**
 * trinity-enterprise#1639, second polish round, mounted:
 *   F1 the approval card reads the run's `decision` block: its title; "Waiting on you"
 *      only when `may_decide`, else "Waiting on a person" with `waits_for_text` and
 *      `why_not_text`; Approve is the primary button, Reject the secondary;
 *   F2 a run whose `display_state` is `waiting_on_person` gets the urgent (orange) badge
 *      on the run page header, the board card, the list's last run and recent runs;
 *   F3 the Steps table's Result cell shows `result_summary` when the read carries one.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises, RouterLinkStub } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { reactive } from 'vue'

vi.mock('axios', () => {
  const inst = { get: vi.fn(() => Promise.resolve({ data: {} })), post: vi.fn(), interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } }, defaults: { headers: { common: {} } } }
  return { default: { ...inst, create: () => inst } }
})
globalThis.ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} }
const route = reactive({ params: {} })
vi.mock('vue-router', async (orig) => ({ ...(await orig()), useRoute: () => route }))

import WorkflowsList from '../../src/views/enterprise/workflows/WorkflowsList.vue'
import WorkflowDetail from '../../src/views/enterprise/workflows/WorkflowDetail.vue'
import WorkflowRun from '../../src/views/enterprise/workflows/WorkflowRun.vue'
import { setReader } from '../../src/stores/workflows'

const stubs = { NavBar: true, 'router-link': RouterLinkStub, RouterLink: RouterLinkStub }
const URGENT = 'status-urgent'

const STEPS = [
  { key: 'st_draft', name: 'Draft the note', agent: 'ruby', kind: 'ai', kind_label: 'AI', after: [] },
  { key: 'st_approve', name: 'Sign off', agent: 'corbin', kind: 'person', kind_label: 'Person', after: ['st_draft'] },
  { key: 'st_publish', name: 'Publish', agent: 'corbin', kind: 'script', kind_label: 'Script', after: ['st_approve'], irreversible: true },
]
const PAGE_STEPS = [
  { key: 'st_draft', name: 'Draft the note', who: 'ruby', kind: 'ai', kind_label: 'AI', state: 'accepted', state_text: 'Done',
    tries: 1, seconds_text: '1m', result_text: 'Produced 2 fields: score, claims.', result_summary: 'score 5, claims 1', cost_text: '$0.04' },
  { key: 'st_approve', name: 'Sign off', who: 'The approver of corbin', kind: 'person', kind_label: 'Person', state: 'awaiting_approval',
    state_text: 'Waiting for a person to approve', tries: 0, seconds_text: '4m', result_text: 'Waiting for a person to approve.', cost_text: 'No cost: a person decides.' },
  { key: 'st_publish', name: 'Publish', who: 'corbin', kind: 'script', kind_label: 'Script', state: 'pending', state_text: 'Not reached yet',
    tries: 0, result_text: 'Not reached yet.', result_summary: null, cost_text: 'No cost: a script.' },
]
const DECISION = (over = {}) => ({
  key: 'st_approve', title: 'Decide: Sign off',
  text: 'Approving lets Publish run; Publish cannot be undone. Rejecting ends the run; it cannot be resumed.',
  may_decide: true, may_approve: true, may_reject: true, why_not_text: null, waits_for_text: null, ...over,
})
const RUN = (over = {}) => ({
  run_no: 44, label: 'Run 44', state: 'running', display_state: 'waiting_on_person', state_text: 'Waiting for a person',
  title: 'Run 44', workflowName: 'Release note', steps: STEPS, pageSteps: PAGE_STEPS, states: {},
  may: { approve: true, reject: true, retry: false, cancel: false },
  may_text: { approve: 'You may approve Sign off.', reject: 'You may reject Sign off.', retry: '', cancel: '' },
  waits_for: { kind: 'person', keys: ['st_approve'], people_email: ['dana@example.com'], text: 'Waiting for the approver of corbin to approve or reject Sign off.' },
  stop_line: null, decision: DECISION(),
  header: { started_by_text: 'Started by hand.', started_at_text: 'Today 15:28', seconds_text: '6m', machine_text: '2m of machine time.',
    person_wait_text: '4m waiting on a person.', cost_text: '$0.04 so far' },
  ...over,
})

beforeEach(() => {
  setActivePinia(createPinia())
  route.params = {}
})

async function mountRun(run) {
  route.params = { slug: 'release-note-x1', runNo: '44' }
  setReader({ run: async () => run, events: async () => ({ events: [] }), step: async () => ({}) })
  const w = mount(WorkflowRun, { global: { stubs } })
  await flushPromises()
  return w
}

describe('F1 — the approval card reads `decision`', () => {
  it('a person who may decide: "Waiting on you", the decision title and text, Approve primary and Reject secondary', async () => {
    const w = await mountRun(RUN())
    const card = w.get('[data-testid="run-waiting-on-you"]')
    expect(card.classes().join(' ')).toContain('border-status-urgent-500') // the card asked of this viewer
    expect(card.get('h2').text()).toBe('Decide: Sign off')
    expect(card.text()).toContain('Publish cannot be undone')
    const approve = card.get('[data-testid="run-approve"]')
    const reject = card.get('[data-testid="run-reject"]')
    const order = card.findAll('button').map((b) => b.attributes('data-testid'))
    expect(order.indexOf('run-approve')).toBeLessThan(order.indexOf('run-reject'))
    expect(approve.classes().join(' ')).toMatch(/action-primary/)
    expect(reject.classes().join(' ')).not.toMatch(/bg-action-primary-6/)
  })

  it('the starter: "Waiting on a person", who it waits for and why not; Reject still offered, no Approve', async () => {
    const w = await mountRun(RUN({
      may: { approve: false, reject: true, retry: false, cancel: true },
      decision: DECISION({ may_decide: false, may_approve: false,
        why_not_text: 'You started this run, so someone else must approve the step that cannot be undone.',
        waits_for_text: 'Waiting for the approver of corbin to decide: dana@example.com.' }),
    }))
    expect(w.find('[data-testid="run-waiting-on-you"]').exists()).toBe(false)
    const card = w.get('[data-testid="run-decision-other"]')
    expect(card.classes().join(' ')).not.toContain('border-status-urgent-500')
    expect(card.get('h2').text()).toBe('Decide: Sign off')
    expect(card.text()).toContain('Waiting for the approver of corbin to decide: dana@example.com.')
    expect(card.text()).toContain('You started this run, so someone else must approve the step that cannot be undone.')
    expect(card.find('[data-testid="run-approve"]').exists()).toBe(false)
    expect(card.find('[data-testid="run-reject"]').exists()).toBe(true)
  })

  it('a viewer who may not decide at all sees no buttons', async () => {
    const w = await mountRun(RUN({
      may: { approve: false, reject: false, retry: false, cancel: false },
      decision: DECISION({ may_decide: false, may_approve: false, may_reject: false,
        why_not_text: 'Only the approver of corbin decides Sign off.', waits_for_text: 'Waiting for the approver of corbin to decide: dana@example.com.' }),
    }))
    const card = w.get('[data-testid="run-decision-other"]')
    expect(card.text()).toContain('Only the approver of corbin decides Sign off.')
    expect(card.findAll('button')).toHaveLength(0)
  })
})

describe('F2 — the waiting display state is urgent everywhere', () => {
  it('the run page header', async () => {
    const w = await mountRun(RUN())
    const badge = w.get('[data-testid="workflow-run-state"]')
    expect(badge.text()).toBe('Waiting for a person')
    expect(badge.classes().join(' ')).toContain(URGENT)
  })

  it('the list\'s last run', async () => {
    setReader({ list: async () => ({ workflows: [{
      id: 'w1', slug: 'release-note-x1', name: 'Release note', status: 'active', status_text: 'Active', steps: [],
      agents: [], open_runs: 1, waiting_on_person: 1,
      last_run: { label: 'Run 44', state: 'running', display_state: 'waiting_on_person', state_text: 'Waiting for a person', at_text: 'Today 15:20' },
    }] }) })
    const w = mount(WorkflowsList, { global: { stubs } })
    await flushPromises()
    const badge = w.get('[data-testid="workflow-last-run-state"]')
    expect(badge.text()).toBe('Waiting for a person')
    expect(badge.classes().join(' ')).toContain(URGENT)
  })

  const CARD = { id: 'r1', run_no: 44, label: 'Run 44', state: 'running', display_state: 'waiting_on_person',
    state_text: 'Waiting for a person', started_at_text: 'Today 15:28',
    at_step: { key: 'st_approve', name: 'Sign off', step_state: 'awaiting_approval', step_state_text: 'Waiting for a person to approve' } }
  async function mountDetail(extra = {}) {
    route.params = { slug: 'release-note-x1' }
    setReader({
      workflow: async () => ({ id: 'w1', slug: 'release-note-x1', name: 'Release note', status: 'active', status_text: 'Active',
        steps: STEPS, tiles: [], may: {}, limits: { open_runs: 5 }, recent_runs: [CARD] }),
      ...extra,
    })
    const w = mount(WorkflowDetail, { global: { stubs } })
    await flushPromises()
    return w
  }

  it('recent runs', async () => {
    const w = await mountDetail()
    const badge = w.get('[data-testid="workflow-recent-run-state"]')
    expect(badge.text()).toBe('Waiting')
    expect(badge.attributes('title')).toBe('Waiting for a person')
    expect(badge.classes().join(' ')).toContain(URGENT)
  })

  it('the board card', async () => {
    const w = await mountDetail({ board: async () => ({ open: [CARD], ended: [], queue_text: '' }) })
    await w.findAll('[role="tab"]').find((x) => x.text() === 'Board').trigger('click')
    await flushPromises()
    const card = w.get('[data-testid="workflow-board-card"]')
    expect(card.attributes('title')).toContain('Waiting for a person')
    expect(card.classes().join(' ')).toContain('border-status-urgent-500')
  })
})

describe('F3 — the Result column', () => {
  it('shows `result_summary` when present, else `result_text`', async () => {
    const w = await mountRun(RUN())
    const rows = w.get('[data-testid="run-steps"]').findAll('tbody tr')
    expect(rows[0].text()).toContain('score 5, claims 1')
    expect(rows[0].text()).not.toContain('Produced 2 fields')
    expect(rows[2].get('[data-testid="run-step-result"]').text()).toBe('') // not reached: the icon says it (#1639)
  })
})
