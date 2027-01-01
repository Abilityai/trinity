// @vitest-environment jsdom
/**
 * trinity-enterprise#1639, redesign pass round two (seen at 1440 px, dark), mounted:
 *   1 Run › Activity: the LATEST five lines, newest first; the time is a clock on one
 *     line (a short day too when the lines span days), full time in `title`; the
 *     platform's own name is not written after a line;
 *   2 Run › Steps: a person step's Who is the person who decides (else the seat in
 *     short words, no avatar); Cost is an en dash; Result is empty while waiting or
 *     not reached;
 *   3 Flow › Recent runs: the short state word, the sentence as `title`;
 *   4 Setup diagram: a person step names the seat in short words, no avatar;
 *   5 Setup › Versions: no "Replaced…" chip;
 *   6 Measures: the strip's value rows share one shape; the day chart's version
 *     mark has no label inside the plot (the heading says it).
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

import WorkflowRun from '../../src/views/enterprise/workflows/WorkflowRun.vue'
import WorkflowDetail from '../../src/views/enterprise/workflows/WorkflowDetail.vue'
import WorkflowSetupTab from '../../src/views/enterprise/workflows/WorkflowSetupTab.vue'
import WorkflowMeasuresTab from '../../src/views/enterprise/workflows/WorkflowMeasuresTab.vue'
import { setReader, useWorkflowsStore } from '../../src/stores/workflows'

const stubs = { NavBar: true, 'router-link': RouterLinkStub, RouterLink: RouterLinkStub }

beforeEach(() => {
  setActivePinia(createPinia())
  route.params = {}
})

const APPROVAL = { text: 'The primary of piper decides; today that is admin@example.com.', deciders_email: ['admin@example.com'] }
const STEPS = [
  { key: 'a', name: 'Draft the note', agent: 'ruby', playbook_name: 'Draft note', kind: 'ai', kind_label: 'AI', after: [] },
  { key: 'b', name: 'Approve', agent: 'piper', kind: 'person', kind_label: 'Person', after: ['a'], approval: APPROVAL },
  { key: 'c', name: 'Publish', agent: 'piper', playbook_name: 'Ship note', kind: 'script', kind_label: 'Script', after: ['b'] },
]
const PAGE_STEPS = [
  { key: 'a', name: 'Draft the note', who: 'ruby', kind: 'ai', kind_label: 'AI', state: 'accepted', state_text: 'Done',
    result_text: 'Produced 1 field: summary.', cost_text: '$0.04' },
  { key: 'b', name: 'Approve', who: 'The primary of piper', kind: 'person', kind_label: 'Person', state: 'awaiting_approval',
    state_text: 'Waiting for a person', result_text: 'Waiting for a person to approve.', cost_text: 'No cost: a person decides.' },
  { key: 'c', name: 'Publish', who: 'piper', kind: 'script', kind_label: 'Script', state: 'pending',
    state_text: 'Not reached yet', result_text: 'Not reached yet.', cost_text: 'No cost: a script.' },
]
const RUN = (over = {}) => ({
  run_no: 44, label: 'Run 44', state: 'running', state_text: 'Running', title: 'Run 44', workflowName: 'Release note',
  steps: STEPS, pageSteps: PAGE_STEPS, states: {}, may: {}, may_text: {}, waits_for: null, stop_line: null, decision: null,
  header: {}, ...over,
})
// Oldest first, as the server keeps them: the last eight of fourteen.
const EV = (id, at, at_text, text, who_text = 'Trinity', who_email = null) => ({ id, at, at_text, text, who_text, who_email })
const EVENTS = {
  total: 14, latest: 8, more_text: 'Showing the last 8 of 14.',
  events: [
    EV(7, '2026-12-11T19:58:00Z', 'Yesterday 19:58', 'Old one.'),
    EV(8, '2026-12-11T20:01:00Z', 'Yesterday 20:01', 'Old two.'),
    EV(9, '2026-12-11T20:05:00Z', 'Yesterday 20:05', 'Old three.'),
    EV(10, '2026-12-11T20:09:00Z', 'Yesterday 20:09', 'Draft the note recorded its result.', 'ruby'),
    EV(11, '2026-12-11T20:10:00Z', 'Yesterday 20:10', 'A person was asked to decide Approve.'),
    EV(12, '2026-12-12T08:00:00Z', 'Today 08:00', 'The question moved to the person who decides now.'),
    EV(13, '2026-12-12T09:00:00Z', 'Today 09:00', 'Twelve.', 'dana@example.com', 'dana@example.com'),
    EV(14, '2026-12-12T09:30:00Z', 'Today 09:30', 'The newest.'),
  ],
}

async function mountRun(run = RUN(), events = EVENTS) {
  route.params = { slug: 'release-note', runNo: '44' }
  setReader({ run: async () => run, events: async () => events, step: async () => ({}) })
  const w = mount(WorkflowRun, { global: { stubs } })
  await flushPromises()
  return w
}

describe('1 — Run › Activity', () => {
  it('the latest five, newest first, a one-line clock with a short day, no platform name', async () => {
    const w = await mountRun()
    const lines = w.findAll('[data-testid="run-record-list"] li')
    expect(lines).toHaveLength(5)
    expect(lines.map((l) => l.get('[data-testid="run-record-text"]').text())).toEqual([
      'The newest.', 'Twelve.', 'The question moved to the person who decides now.',
      'A person was asked to decide Approve.', 'Draft the note recorded its result.',
    ])
    const times = lines.map((l) => l.get('[data-testid="run-record-time"]'))
    // Two days in view: a short day and the clock, one line, never the full "Yesterday".
    expect(times[0].text()).toBe('Sat 09:30')
    expect(times[4].text()).toBe('Fri 20:09')
    expect(times[4].attributes('title')).toBe('Yesterday 20:09')
    for (const t of times) {
      expect(t.text()).not.toContain('Yesterday')
      expect(t.classes()).toContain('whitespace-nowrap')
    }
    // The platform itself is not named; an agent and a person are.
    expect(lines[0].find('[data-testid="run-record-who"]').exists()).toBe(false)
    expect(lines[1].get('[data-testid="run-record-who"]').text()).toBe('dana')
    expect(lines[4].get('[data-testid="run-record-who"]').text()).toBe('ruby')
    // Expanded: every line still newest first.
    useWorkflowsStore().eventsFull = true
    await flushPromises()
    const all = w.findAll('[data-testid="run-record-list"] li')
    expect(all).toHaveLength(8)
    expect(all[7].get('[data-testid="run-record-text"]').text()).toBe('Old one.')
  })

  it('lines from one day show the clock only', async () => {
    const one = { ...EVENTS, events: EVENTS.events.slice(5) }
    const w = await mountRun(RUN(), one)
    const times = w.findAll('[data-testid="run-record-time"]').map((t) => t.text())
    expect(times).toEqual(['09:30', '09:00', '08:00'])
  })
})

describe('2 — Run › Steps', () => {
  it('Who is the person who decides; Cost is an en dash; Result is empty while waiting or not reached', async () => {
    const w = await mountRun()
    const [draft, approve, publish] = w.findAll('[data-testid="run-step-row"]')
    const who = approve.get('[data-testid="run-step-who"]')
    expect(who.get('[data-testid="workflow-person"]').text()).toBe('Aadmin')
    expect(who.text()).not.toContain('The')
    expect(approve.get('[data-testid="run-step-cost"]').text()).toBe('–')
    expect(publish.get('[data-testid="run-step-cost"]').text()).toBe('–')
    expect(draft.get('[data-testid="run-step-cost"]').text()).toBe('$0.04')
    expect(approve.get('[data-testid="run-step-result"]').text()).toBe('')
    expect(publish.get('[data-testid="run-step-result"]').text()).toBe('')
    expect(draft.get('[data-testid="run-step-result"]').text()).toBe('Produced 1 field: summary.')
  })

  it('no one named to decide: the seat in short words, no avatar', async () => {
    const steps = STEPS.map((s) => (s.key === 'b' ? { ...s, approval: { text: APPROVAL.text, deciders_email: [] } } : s))
    const w = await mountRun(RUN({ steps }))
    const who = w.findAll('[data-testid="run-step-row"]')[1].get('[data-testid="run-step-who"]')
    expect(who.find('[data-testid="workflow-person"]').exists()).toBe(false)
    expect(who.text()).toBe('Primary of piper')
  })
})

describe('3 — Flow › Recent runs', () => {
  it('the short state word in the row, the sentence as its title', async () => {
    route.params = { slug: 'release-note' }
    const runs = [
      { run_no: 28, label: 'Run 28', state: 'running', display_state: 'waiting_on_person', state_text: 'Waiting for a person to approve Approve' },
      { run_no: 27, label: 'Run 27', state: 'running', state_text: 'Running at Draft the note' },
      { run_no: 26, label: 'Run 26', state: 'stopped', state_text: 'Stopped at Publish' },
      { run_no: 25, label: 'Run 25', state: 'completed', state_text: 'Completed' },
      { run_no: 24, label: 'Run 24', state: 'cancelled', state_text: 'Cancelled by dana' },
      { run_no: 23, label: 'Run 23', state: 'rejected', state_text: 'Rejected at Approve' },
    ]
    setReader({ workflow: async () => ({ slug: 'release-note', name: 'Release note', status: 'active', version_no: 2, steps: STEPS, tiles: [], may: {}, recent_runs: runs }) })
    const w = mount(WorkflowDetail, { global: { stubs } })
    await flushPromises()
    const cells = w.findAll('[data-testid="workflow-recent-run-state"]')
    expect(cells.map((c) => c.text())).toEqual(['Waiting', 'Running', 'Stopped', 'Completed', 'Cancelled', 'Rejected'])
    expect(cells[0].attributes('title')).toBe('Waiting for a person to approve Approve')
    for (const c of cells) expect(c.find('.truncate').exists()).toBe(false)
  })
})

describe('4 and 5 — Setup', () => {
  it('the person box names the seat in short words with no avatar; no "Replaced" chip', async () => {
    useWorkflowsStore().setup = { hasLoaded: true, loading: false, error: null, data: {
      describes_version_no: 2, schedule_text: 'Starts by hand.', limits: {}, limits_text: '', steps: STEPS, may_do: [],
      versions: [
        { version_no: 2, current: true, state_text: 'In use', saved_by_email: 'admin@example.com', changes: [] },
        { version_no: 1, current: false, state_text: 'Replaced by a later version', saved_by_email: 'admin@example.com', changes: [], change_text: 'First version.' },
      ] } }
    const w = mount(WorkflowSetupTab, { props: { slug: 'release-note' }, global: { stubs } })
    await flushPromises()
    const boxes = w.findAll('[data-testid="workflow-flow-canvas"] [data-testid="workflow-step"]')
    const sub = boxes[1].get('[data-testid="workflow-step-sub"]')
    expect(sub.text()).toBe('Primary of piper')
    expect(sub.find('[data-testid="workflow-person"]').exists()).toBe(false)
    expect(sub.get('span.truncate').attributes('title')).toBe(APPROVAL.text)
    // The other boxes keep the agent's avatar by the skill.
    expect(boxes[0].get('[data-testid="workflow-step-sub"]').find('[data-testid="workflow-person"]').exists()).toBe(true)
    const v1 = w.findAll('[data-testid="workflow-setup-version"]')[1]
    expect(v1.text()).not.toContain('Replaced')
  })
})

describe('6 — Measures', () => {
  const DAY = (date, t, vno = null) => ({ date, label: date.slice(8), runs: t ? 6 : 0, typical_seconds: t, typical_text: t ? `${t}s` : '', version_no: vno, text: `${date}: x.` })
  const BODY = {
    days: 7, describes_version_no: 2, period_text: 'x',
    lead_time: { runs: 20, median_text: '2m', p90_text: '5m', enough: true, text: 'x' },
    counts: { started: 22, finished: 20, text: '22 started.' }, right_first_time: { share: 0.9, text: 'x' }, steps: [],
    per_day: [DAY('2026-12-10', 100), DAY('2026-12-11', 120, 2), DAY('2026-12-12', 90)],
  }
  it('all five value rows have one shape; the version mark has no label in the plot', async () => {
    setReader({ measures: async () => BODY })
    const w = mount(WorkflowMeasuresTab, { props: { slug: 'release-note', wf: { version_no: 2 } } })
    await flushPromises()
    const rows = ['typical', 'p90', 'rft', 'runs', 'cost'].map((k) => w.get(`[data-testid="tile-${k}"] [data-testid="tile-value-row"]`))
    const shape = rows[0].classes().join(' ')
    for (const r of rows) expect(r.classes().join(' ')).toBe(shape)
    expect(shape).toMatch(/\bh-8\b/)
    // The note beside a value never clips, so it never moves the line's baseline.
    const aside = w.get('[data-testid="tile-runs"] [data-testid="tile-aside"]')
    expect(aside.text()).toBe('20 finished')
    expect(aside.classes()).not.toContain('truncate')
    expect(w.findAll('[data-testid="measures-version-mark"]')).toHaveLength(1)
    expect(w.find('[data-testid="measures-version-label"]').exists()).toBe(false)
    expect(w.get('[data-testid="measures-day-chart"] h2').element.parentElement.textContent).toContain('Version 2')
  })
})
