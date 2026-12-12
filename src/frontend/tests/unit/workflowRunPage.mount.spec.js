// @vitest-environment jsdom
/**
 * trinity-enterprise#1639 — the run page, mounted: loading, failed, empty and
 * ready; the header sentence; the Steps table; the selected-step panel with
 * "Read it" and its plain refusal; Approve / Reject / Retry / Cancel shown
 * only when `may` allows them (and the server's sentence otherwise); the
 * acknowledgement tick gating Retry; Cancel behind a confirm that restates the
 * consequence; the Record with "Full history". No key, slug, id or code is
 * rendered.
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
const route = reactive({ params: { slug: 'release-note-x1', runNo: '44' } })
vi.mock('vue-router', async (orig) => ({ ...(await orig()), useRoute: () => route }))

import WorkflowRun from '../../src/views/enterprise/workflows/WorkflowRun.vue'
import { setReader, useWorkflowsStore, VALUES_REFUSED } from '../../src/stores/workflows'

const stubs = { NavBar: true, 'router-link': RouterLinkStub, RouterLink: RouterLinkStub }
const mountView = () => mount(WorkflowRun, { global: { stubs } })
const NEVER = /release-note-x1|run-id-44|exec-id-|st_draft|st_approve|st_publish|awaiting_approval|step_failed|acknowledge_may_have_acted/

const DIAGRAM = [
  { key: 'st_draft', name: 'Draft the note', agent: 'ruby', kind: 'ai', kind_label: 'AI', after: [] },
  { key: 'st_approve', name: 'Approve', agent: 'corbin', kind: 'person', kind_label: 'Person', after: ['st_draft'] },
  { key: 'st_publish', name: 'Publish', agent: 'corbin', kind: 'script', kind_label: 'Script', after: ['st_approve'],
    irreversible: true, irreversible_text: 'Cannot be undone. Runs once, only after approval.' },
]
const PAGE_STEPS = [
  { key: 'st_draft', name: 'Draft the note', who: 'ruby', kind: 'ai', kind_label: 'AI', state: 'accepted', state_text: 'Done',
    tries: 1, tries_text: 'Ran once.', seconds_text: '1m 12s', result_text: 'Produced 1 field: summary.', cost: 0.04,
    cost_text: '$0.04', execution: { id: 'exec-id-1', agent: 'ruby', link: '/agents/ruby/executions/exec-id-1' } },
  { key: 'st_approve', name: 'Approve', who: 'The primary of corbin', kind: 'person', kind_label: 'Person',
    state: 'awaiting_approval', state_text: 'Waiting for a person', tries: 0, tries_text: 'Not run yet.',
    seconds_text: '4m 01s', result_text: 'No decision yet.', cost: null, cost_text: 'No cost: a person decides.', execution: null },
  { key: 'st_publish', name: 'Publish', who: 'corbin', kind: 'script', kind_label: 'Script', state: 'pending',
    state_text: 'Not started', tries: 0, tries_text: 'Not run yet.', seconds_text: null, result_text: 'Not reached yet.',
    cost: null, cost_text: 'Not recorded', execution: null },
]
const MAY_ALL = { approve: true, reject: true, retry: false, retry_needs_acknowledgement: false, cancel: true }
const MAY_NONE = { approve: false, reject: false, retry: false, retry_needs_acknowledgement: false, cancel: false }
const RUN = (over = {}) => ({
  id: 'run-id-44', run_no: 44, label: 'Run 44', state: 'running', state_text: 'Waiting for approval',
  title: 'Run 44', workflowName: 'Release note', steps: DIAGRAM, pageSteps: PAGE_STEPS,
  states: { st_draft: 'done', st_approve: 'waiting', st_publish: 'not_started' },
  header: { started_by_email: 'dana@example.com', started_by_text: 'Started by hand.', started_at: '2026-12-01T09:02:00Z',
    seconds_text: '6m 10s', machine_text: '2m 09s of machine time.', person_wait_text: '4m 01s waiting on a person.',
    cost_text: '$0.07 so far' },
  waits_for: { kind: 'person', keys: ['st_approve'], people_email: ['dana@example.com'],
    text: 'Waiting for the primary of corbin to approve or reject Approve.' },
  may: MAY_ALL,
  may_text: { approve: 'You may approve Approve.', reject: 'You may reject Approve; the run ends and cannot be resumed.',
    retry: 'Only a stopped run is retried.', cancel: 'You may cancel this run.' },
  stop_line: null,
  ...over,
})
const EVENTS = { events: [{ id: 1, at: '2026-12-01T09:02:11Z', act: 'start', station_key: null, text: 'The run started by hand.', who_text: 'dana@example.com' }],
  total: 23, latest: 8, more_text: 'Showing the last 1 of 23.' }
const STEP = { key: 'st_draft', name: 'Draft the note', state_text: 'Done', given_text: 'Given 2 fields: topic, audience.',
  produced_text: 'Produced 1 field: summary.', tries_text: 'Ran once.',
  tries: [{ attempt: 1, kind: 'run', kind_text: 'Ran the step.', outcome: 'accepted', outcome_text: 'Accepted', error_code: null, why_text: null, seconds_text: '1m 12s', execution: null }],
  values_text: 'Only the field names are shown. People who can open the step\'s agent can ask for the values.' }

function readers(run = RUN(), extra = {}) {
  setReader({ run: async () => run, events: async () => EVENTS, step: async () => STEP, ...extra })
}

beforeEach(() => {
  setActivePinia(createPinia())
  http.get.mockReset()
  http.post.mockReset()
  route.params = { slug: 'release-note-x1', runNo: '44' }
})

describe('states', () => {
  it('loading, then failed with the server sentence', async () => {
    let fail
    setReader({ run: () => new Promise((_, rej) => { fail = rej }), events: async () => EVENTS })
    const w = mountView()
    await flushPromises()
    expect(w.find('[data-testid="workflow-page-loading"]').exists()).toBe(true)
    fail({ response: { data: { detail: { code: 'run_not_found', message: 'Run not found.' } } } })
    await flushPromises()
    expect(w.text()).toContain('Run not found.')
    expect(w.text()).not.toMatch(/run_not_found/)
  })

  it('empty when the run has no steps', async () => {
    readers(RUN({ steps: [], pageSteps: [] }))
    const w = mountView()
    await flushPromises()
    expect(w.find('[data-testid="workflow-page-empty"]').text()).toContain('This run has no steps')
  })

  it('ready: breadcrumb, title, badge, header sentence, steps and record; no key, slug or id', async () => {
    readers()
    const w = mountView()
    await flushPromises()
    expect(w.find('nav').text()).toMatch(/Workflows\s*\/\s*Release note\s*\/\s*Run 44/)
    expect(w.find('[data-testid="workflow-run-title"]').text()).toBe('Run 44')
    expect(w.find('[data-testid="workflow-run-state"]').text()).toBe('Waiting for approval')
    // The meta row is short items; the full sentence is its title (redesign).
    const meta = w.find('[data-testid="workflow-run-header"]')
    expect(meta.text()).not.toContain('@')
    const h = meta.attributes('title')
    expect(h).toContain('Started by hand by dana@example.com')
    expect(h).toContain('2m 09s of machine time.')
    expect(h).toContain('4m 01s waiting on a person.')
    expect(h).toContain('$0.07 so far')
    const rows = w.findAll('[data-testid="run-step-row"]')
    expect(rows).toHaveLength(3)
    expect(rows[0].text()).toContain('Produced 1 field: summary.')
    expect(rows[0].find('[data-testid="run-step-open"]').exists()).toBe(true) // the chevron to the step detail
    // A person step's Cost cell reads "None"; the server's sentence is its title (#1639).
    expect(rows[1].get('[data-testid="run-step-cost"]').text()).toBe('None')
    expect(rows[1].get('[data-testid="run-step-cost"]').attributes('title')).toBe('No cost: a person decides.')
    expect(w.find('[data-testid="run-record-list"]').text()).toContain('The run started by hand.')
    expect(w.text()).not.toMatch(NEVER)
  })
})

describe('waiting on you', () => {
  it('Approve and Reject when may allows, with the consequence restated; they call the existing routes', async () => {
    readers()
    http.post.mockResolvedValue({ data: {} })
    const w = mountView()
    await flushPromises()
    const card = w.find('[data-testid="run-waiting-on-you"]')
    expect(card.exists()).toBe(true)
    expect(card.find('[data-testid="run-approve-consequence"]').text()).toContain('Approving lets Publish run. Cannot be undone.')
    expect(card.html()).toContain('the run ends and cannot be resumed')
    await card.find('[data-testid="run-approve"]').trigger('click')
    await flushPromises()
    expect(http.post).toHaveBeenCalledWith('/api/enterprise/workflows/runs/run-id-44/steps/st_approve/approve', {})
  })

  it('without may: no Approve / Reject / Retry / Cancel, and the server says who it waits for', async () => {
    readers(RUN({ may: MAY_NONE, may_text: { ...RUN().may_text, approve: 'Only the primary of corbin decides Approve.' } }))
    const w = mountView()
    await flushPromises()
    for (const id of ['run-approve', 'run-reject', 'run-retry', 'run-cancel']) {
      expect(w.find(`[data-testid="${id}"]`).exists()).toBe(false)
    }
    expect(w.find('[data-testid="run-waits-for"]').text()).toContain('Waiting for the primary of corbin to approve or reject Approve.')
    expect(w.find('[data-testid="run-approve-text"]').text()).toBe('Only the primary of corbin decides Approve.')
  })

  it('a refused decision shows the server sentence', async () => {
    readers()
    http.post.mockRejectedValue({ response: { data: { detail: { code: 'starter_may_not_approve', message: 'You started this run, so you may not approve it.' } } } })
    const w = mountView()
    await flushPromises()
    await w.find('[data-testid="run-approve"]').trigger('click')
    await flushPromises()
    expect(w.find('[data-testid="run-refusal"]').text()).toBe('You started this run, so you may not approve it.')
    expect(w.text()).not.toMatch(/starter_may_not_approve/)
  })
})

describe('stopped run', () => {
  const STOPPED = (may) => RUN({
    state: 'stopped', state_text: 'Stopped', stop_line: 'Stopped at Draft the note: A step failed.',
    waits_for: { kind: 'person', keys: ['st_draft'], people_email: ['owner@example.com'], text: 'Waiting for a person to decide: retry, accept the output instead, or cancel.' },
    may, may_text: { ...RUN().may_text, retry: may.retry ? 'You may retry. The step may already have acted, so confirm that running it again is safe.' : 'Only the workflow\'s owner, its stop owner or an admin retries.' },
  })

  it('Retry waits for the acknowledgement tick, then posts it', async () => {
    readers(STOPPED({ ...MAY_NONE, retry: true, retry_needs_acknowledgement: true, cancel: true }))
    http.post.mockResolvedValue({ data: {} })
    const w = mountView()
    await flushPromises()
    expect(w.find('[data-testid="run-stop-line"]').text()).toContain('Stopped at Draft the note: A step failed.')
    const retry = w.find('[data-testid="run-retry"]')
    expect(retry.attributes('disabled')).toBeDefined()
    await w.find('[data-testid="run-retry-ack"]').setValue(true)
    expect(w.find('[data-testid="run-retry"]').attributes('disabled')).toBeUndefined()
    await w.find('[data-testid="run-retry"]').trigger('click')
    await flushPromises()
    expect(http.post).toHaveBeenCalledWith('/api/enterprise/workflows/runs/run-id-44/retry', { acknowledge_may_have_acted: true })
  })

  it('without may.retry the refusal sentence shows and Retry is hidden', async () => {
    readers(STOPPED(MAY_NONE))
    const w = mountView()
    await flushPromises()
    expect(w.find('[data-testid="run-retry"]').exists()).toBe(false)
    expect(w.find('[data-testid="run-retry-text"]').text()).toBe('Only the workflow\'s owner, its stop owner or an admin retries.')
  })

  it('Cancel run asks first, restating the consequence, then posts', async () => {
    readers(STOPPED({ ...MAY_NONE, cancel: true }))
    http.post.mockResolvedValue({ data: {} })
    const w = mountView()
    await flushPromises()
    await w.find('[data-testid="run-cancel"]').trigger('click')
    expect(http.post).not.toHaveBeenCalled()
    expect(w.find('[data-testid="run-cancel-confirm"]').html()).toContain('cannot be resumed or retried')
    await w.find('[data-testid="run-cancel-yes"]').trigger('click')
    await flushPromises()
    expect(http.post).toHaveBeenCalledWith('/api/enterprise/workflows/runs/run-id-44/cancel', {})
  })
})

describe('selected step and record', () => {
  it('selecting a step shows its sentences; "Read it" refused says so plainly', async () => {
    readers(RUN(), { step: async (_s, _r, _k, values) => { if (values) throw { response: { status: 404, data: { detail: { code: 'run_not_found', message: 'Run not found.' } } } }; return STEP } })
    const w = mountView()
    await flushPromises()
    await w.findAll('[data-testid="run-step-row"]')[0].trigger('click')
    await flushPromises()
    const panel = w.find('[data-testid="run-step-panel"]')
    expect(panel.find('[data-testid="step-given"]').text()).toBe('Given 2 fields: topic, audience.')
    expect(panel.find('[data-testid="step-produced"]').text()).toBe('Produced 1 field: summary.')
    expect(panel.findAll('[data-testid="step-try"]')).toHaveLength(1)
    await panel.find('[data-testid="step-read"]').trigger('click')
    await flushPromises()
    expect(w.find('[data-testid="step-values-refused"]').text()).toBe(VALUES_REFUSED)
    expect(w.text()).not.toMatch(NEVER)
  })

  it('"Read it" allowed shows the values', async () => {
    readers(RUN(), { step: async (_s, _r, _k, values) => (values ? { ...STEP, given_values: { topic: 'Launch' }, produced_values: { summary: 'Short note' }, values_text: 'The values are shown.' } : STEP) })
    const w = mountView()
    await flushPromises()
    await w.findAll('[data-testid="run-step-row"]')[0].trigger('click')
    await flushPromises()
    await w.find('[data-testid="step-read"]').trigger('click')
    await flushPromises()
    expect(w.find('[data-testid="run-step-panel"]').text()).toContain('Short note')
    expect(w.find('[data-testid="step-read"]').exists()).toBe(false)
  })

  it('"Full history" reads every event', async () => {
    const events = vi.fn(async () => EVENTS)
    readers(RUN(), { events })
    const w = mountView()
    await flushPromises()
    expect(events).toHaveBeenLastCalledWith('release-note-x1', '44', 8)
    await w.find('[data-testid="run-record-full"]').trigger('click')
    await flushPromises()
    expect(events).toHaveBeenLastCalledWith('release-note-x1', '44', null)
    expect(useWorkflowsStore().eventsFull).toBe(true)
  })
})

describe('ent#1639 round 5: a try is one sentence from the server', () => {
  it('renders the try text ("Done in 25s.", "Failed after 25s: …"), never "Unknown"', async () => {
    const tries = [
      { attempt: 1, kind: 'run', kind_text: 'Ran the step.', outcome: 'success', outcome_text: 'Done', text: 'Done in 25s.', error_code: null, why_text: null, seconds_text: '25s', execution: null },
      { attempt: 2, kind: 'run', kind_text: 'Ran the step.', outcome: 'failed', outcome_text: 'Failed', text: 'Failed after 25s: a step failed.', error_code: 'step_failed', why_text: 'A step failed.', seconds_text: '25s', execution: null },
    ]
    readers(RUN(), { step: async () => ({ ...STEP, tries }) })
    const w = mountView()
    await flushPromises()
    await w.findAll('[data-testid="run-step-row"]')[0].trigger('click')
    await flushPromises()
    const lines = w.findAll('[data-testid="step-try"]').map((l) => l.text().replace(/\s+/g, ' '))
    expect(lines).toEqual(['Ran the step. Done in 25s.', 'Ran the step. Failed after 25s: a step failed.'])
    expect(w.text()).not.toContain('Unknown')
  })
})
