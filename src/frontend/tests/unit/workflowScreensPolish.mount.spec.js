// @vitest-environment jsdom
/**
 * The workflow screens' polish round, mounted (seen on a live build at 1440 wide):
 *   F1 every time shown is the server's `<field>_text`; no page formats one; each
 *      page header says "Times in UTC" once;
 *   F2 All workflows: the step strip shows `short` in the kind colours with a
 *      legend line; "Saved by" shows `saved_by_text`;
 *   F3 Setup: "In plain words" is the first card; the Skill column shows `playbook_name`;
 *   F4 Board: the waiting column says the runs read's `queue_text`;
 *   F5 Run page Steps table: percent widths on the header cells, Result takes the slack,
 *      "Who" and "See the work" do not wrap;
 *   F6 Measures "Typical time by day": a column per returned day with its label, a
 *      baseline tick on a day with no finished run, values over the tallest and the
 *      latest bar, the version label kept inside the plot;
 *   F7 the flow diagram shrinks its gaps, then its cards, to fit seven columns in
 *      the width it has, and scrolls only past that.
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
import WorkflowMeasuresTab from '../../src/views/enterprise/workflows/WorkflowMeasuresTab.vue'
import WorkflowFlowDiagram from '../../src/components/workflows/WorkflowFlowDiagram.vue'
import { setReader } from '../../src/stores/workflows'

const stubs = { NavBar: true, 'router-link': RouterLinkStub, RouterLink: RouterLinkStub }
// A raw ISO time, or the ISO times formatted locally (09:0x), must never reach the
// screen; the server texts read 15:xx so the two cannot be confused.
const RAW_TIME = /\d{4}-\d{2}-\d{2}T|\b0?9:0\d\b/

async function openTab(w, label) {
  await w.findAll('[role="tab"]').find((x) => x.text() === label).trigger('click')
  await flushPromises()
}
const utcNotes = (w) => w.findAll('[data-testid="workflow-times-utc"]')

const STEPS = [
  { key: 'st_draft', name: 'Draft the note', agent: 'ruby', playbook: 'draft-note', playbook_name: 'Draft note', kind: 'ai', kind_label: 'AI', after: [], after_names: [] },
  { key: 'st_approve', name: 'Approve', agent: 'corbin', kind: 'person', kind_label: 'Person', after: ['st_draft'], after_names: ['Draft the note'],
    approval: { text: 'The primary of corbin decides.' } },
  { key: 'st_publish', name: 'Publish', agent: 'corbin', playbook: 'publish-it', playbook_name: 'Publish it', kind: 'script', kind_label: 'Script', after: ['st_approve'], after_names: ['Approve'] },
]
const OVERVIEW = () => ({
  id: 'wf-id-1', slug: 'release-note-x1', name: 'Release note', status: 'active', status_text: 'Active', version_no: 3,
  steps: STEPS, summary_text: '3 steps.', tiles: [], may: {}, limits: { open_runs: 5 },
  recent_runs: [{ id: 'r1', run_no: 44, label: 'Run 44', state: 'running', state_text: 'Running',
    started_at: '2026-12-11T09:02:00Z', started_at_text: 'Today 15:28' }],
})

beforeEach(() => {
  setActivePinia(createPinia())
  route.params = {}
})

describe('F1 + F2 — All workflows', () => {
  const ITEM = {
    id: 'wf-id-1', slug: 'release-note-x1', name: 'Release note', status: 'active', status_text: 'Active',
    saved_by_email: 'dana@example.com', saved_by_text: 'Saved by dana@example.com.',
    steps: [
      { name: 'Draft', kind: 'ai', kind_label: 'AI', short: 'AI' },
      { name: 'Count', kind: 'script', kind_label: 'Script', short: 'S' },
      { name: 'Approve', kind: 'person', kind_label: 'Person', short: 'P' },
    ],
    agents: ['ruby'], open_runs: 1, waiting_on_person: 0,
    last_run: { label: 'Run 44', at: '2026-12-11T09:00:00Z', at_text: 'Today 15:20' },
    right_first_time: { share: 1 },
  }
  async function mountList() {
    setReader({ list: async () => ({ workflows: [ITEM] }) })
    const w = mount(WorkflowsList, { global: { stubs } })
    await flushPromises()
    return w
  }

  it('shows the server time text and "Times in UTC" once', async () => {
    const w = await mountList()
    expect(w.get('[data-testid="workflow-list"]').text()).toContain('Run 44, Today 15:20')
    expect(w.text()).not.toMatch(RAW_TIME)
    expect(utcNotes(w)).toHaveLength(1)
    expect(utcNotes(w)[0].text()).toBe('Times in UTC')
  })

  it('the strip shows `short` in the kind colours, with a legend; Saved by is `saved_by_text`', async () => {
    const w = await mountList()
    const chips = w.get('[data-testid="workflow-step-strip"]').findAll('span.inline-flex.items-center.rounded-full, span[class*="bg-"]')
      .filter((c) => /^(AI|S|P)(:|$)/.test(c.text()))
    expect(chips.map((c) => c.text().split(':')[0])).toEqual(['AI', 'S', 'P'])
    expect(chips[0].classes().join(' ')).toContain('accent-purple')
    expect(chips[1].classes().join(' ')).toContain('gray')
    expect(chips[2].classes().join(' ')).toContain('status-urgent') // the orange token
    const legend = w.get('[data-testid="workflow-kind-legend"]').text()
    expect(legend).toMatch(/S\s*a script/)
    expect(legend).toMatch(/AI\s*an AI step/)
    expect(legend).toMatch(/P\s*a person decides/)
    expect(w.get('[data-testid="workflow-saved-by"]').text()).toBe('Saved by dana@example.com.')
  })
})

describe('F1 + F3 + F4 — one workflow', () => {
  const SETUP = {
    describes_version_no: 3, read_only_text: 'Read-only.', plain_words: ['ruby runs Draft the note first.'],
    steps: STEPS, schedule_text: 'By hand.', limits_text: 'At most 5 open runs.', may_do: [],
    versions: [{ version_no: 3, current: true, state_text: 'In use', saved_by_email: 'owner@example.com',
      saved_at: '2026-12-11T09:00:00Z', saved_at_text: 'Today 15:20', accepted_by_email: ['dana@example.com'],
      accepted_at: '2026-12-10T09:00:00Z', accepted_at_text: 'Yesterday 15:10', change_text: 'First version.' }],
  }
  async function mountDetail(extra = {}) {
    route.params = { slug: 'release-note-x1' }
    setReader({ workflow: async () => OVERVIEW(), setup: async () => SETUP, ...extra })
    const w = mount(WorkflowDetail, { global: { stubs } })
    await flushPromises()
    return w
  }

  it('the header says "Times in UTC" once; recent runs show the server time text', async () => {
    const w = await mountDetail()
    expect(utcNotes(w)).toHaveLength(1)
    expect(w.text()).toContain('Today 15:28')
    expect(w.text()).not.toMatch(RAW_TIME)
  })

  it('Setup: "In plain words" is the first card; Skill is `playbook_name`; version times are server text', async () => {
    const w = await mountDetail()
    await openTab(w, 'Setup')
    const setup = w.get('[data-testid="workflow-setup"]')
    const headings = setup.findAll('h3').map((h) => h.text())
    expect(headings[0]).toBe('In plain words')
    const cells = setup.get('[data-testid="workflow-setup-steps"]').findAll('tbody tr').map((r) => r.findAll('td')[2].text())
    expect(cells).toEqual(['Draft note', '', 'Publish it'])
    const versions = setup.get('[data-testid="workflow-setup-versions"]').text()
    expect(versions).toContain('Today 15:20')
    expect(versions).toContain('Yesterday 15:10')
    expect(w.text()).not.toMatch(RAW_TIME)
  })

  it('Board: the waiting column says `queue_text`; finished times are server text', async () => {
    const w = await mountDetail({
      board: async () => ({
        open: [], queue_text: 'Runs wait here when more than 5 are open.',
        ended: [{ id: 'r40', run_no: 40, label: 'Run 40', state: 'completed', state_text: 'Completed',
          finished_at: '2026-12-11T09:00:00Z', finished_at_text: 'Today 15:20', seconds_text: '0.4s' }],
      }),
    })
    await openTab(w, 'Board')
    const queue = w.findAll('[data-testid="workflow-board-column"]')[0]
    expect(queue.text()).toContain('Runs wait here when more than 5 are open.')
    expect(queue.text()).not.toContain('Over the')
    expect(w.get('[data-testid="workflow-finished"]').text()).toContain('Today 15:20')
    expect(w.text()).not.toMatch(RAW_TIME)
  })
})

describe('F1 + F5 — the run page', () => {
  const PAGE_STEPS = [
    { key: 'st_draft', name: 'Draft the note', who: 'ruby', kind: 'ai', kind_label: 'AI', state: 'accepted', state_text: 'Done',
      tries: 1, seconds_text: '0.4s', result_text: 'Produced 1 field: summary.', cost_text: '$0.04',
      execution: { link: '/agents/ruby/executions/e1' } },
    { key: 'st_approve', name: 'Approve', who: 'The primary of corbin', kind: 'person', kind_label: 'Person', state: 'awaiting_approval',
      state_text: 'Waiting for a person', tries: 0, seconds_text: '4m 01s', result_text: 'No decision yet.', cost_text: 'No cost: a person decides.' },
  ]
  const RUN = {
    run_no: 44, state: 'running', state_text: 'Running', title: 'Run 44', workflowName: 'Release note',
    steps: STEPS, pageSteps: PAGE_STEPS, states: {}, may: {}, may_text: {}, stop_line: null, waits_for: null,
    header: { started_by_text: 'Started by hand.', started_by_email: 'dana@example.com', started_at: '2026-12-11T09:02:00Z',
      started_at_text: 'Today 15:28', seconds_text: '6m 10s', machine_text: '2m of machine time.',
      person_wait_text: 'Nobody was waited on.', cost_text: 'No AI steps in this run.' },
  }
  const EVENTS = { events: [{ id: 1, at: '2026-12-11T09:02:11Z', at_text: 'Today 15:28', text: 'The run started by hand.', who_text: '' }] }
  async function mountRun() {
    route.params = { slug: 'release-note-x1', runNo: '44' }
    setReader({ run: async () => RUN, events: async () => EVENTS, step: async () => ({}) })
    const w = mount(WorkflowRun, { global: { stubs } })
    await flushPromises()
    return w
  }

  it('the header and the record use the server time text; "Times in UTC" once', async () => {
    const w = await mountRun()
    expect(w.get('[data-testid="workflow-run-header"]').text()).toContain('at Today 15:28.')
    expect(w.get('[data-testid="workflow-run-header"]').text()).toContain('AI cost: No AI steps in this run.')
    expect(w.get('[data-testid="workflow-run-header"]').text()).not.toContain('..')
    expect(w.get('[data-testid="run-record-list"]').text()).toContain('Today 15:28')
    expect(utcNotes(w)).toHaveLength(1)
    expect(w.text()).not.toMatch(RAW_TIME)
  })

  // Third round (#1639): every header now carries its width, Result 20% (workflowPolish3.mount.spec.js).
  it('Steps table: fixed layout, percent widths on every header summing to 100; Who and See the work do not wrap', async () => {
    const w = await mountRun()
    const table = w.get('[data-testid="run-steps"]')
    expect(table.classes()).toContain('table-fixed')
    const heads = table.findAll('thead th')
    const widths = Object.fromEntries(heads.map((h) => [h.text(), h.element.style.width]))
    for (const wd of Object.values(widths)) expect(wd).toMatch(/^\d+%$/)
    const total = Object.values(widths).reduce((a, x) => a + parseFloat(x), 0)
    expect(total).toBe(100)
    expect(widths.Result).toBe('20%')
    const row = table.findAll('tbody tr')[0].findAll('td')
    expect(row[1].classes()).toContain('whitespace-nowrap')
    expect(row[8].classes()).toContain('whitespace-nowrap')
    expect(row[8].text()).toBe('See the work')
  })
})

describe('F6 — Measures, typical time by day', () => {
  const DAY = (date, label, t, vno = null) => ({
    date, label, runs: t == null ? 0 : 3, typical_seconds: t, typical_text: t == null ? null : `${t}s`,
    version_no: vno, text: `${label}: x.`,
  })
  const BODY = (perDay) => ({
    days: 7, period_text: 'The last 7 days.', lead_time: { enough: false, text: 'Too few.' },
    counts: { started: 4, text: '4 started.' }, right_first_time: {},
    steps: [{ key: 'k', name: 'Count', kind: 'script', kind_label: 'Script', times_run: 3, typical_seconds: 1, typical_text: '1s', cost: null, cost_text: 'Not counted: a script step.' }],
    longest_wait: { text: 'No run waited.' }, per_day: perDay,
  })
  const WEEK = [DAY('2026-12-05', 'Sat', 30), DAY('2026-12-06', 'Sun', null), DAY('2026-12-07', 'Mon', 90),
    DAY('2026-12-08', 'Tue', 40), DAY('2026-12-09', 'Wed', null), DAY('2026-12-10', 'Thu', 50), DAY('2026-12-11', 'Fri', 20, 2)]
  async function mountTab(perDay = WEEK) {
    setReader({ measures: async () => BODY(perDay) })
    const w = mount(WorkflowMeasuresTab, { props: { slug: 's', wf: { version_no: 2 } } })
    await flushPromises()
    return w
  }

  it('one evenly spaced column per returned day, each with its server label', async () => {
    const w = await mountTab()
    const plot = w.get('[data-testid="measures-day-plot"]')
    expect(plot.element.style.gridTemplateColumns).toBe('repeat(7, minmax(0, 1fr))')
    expect(plot.findAll('[data-testid="measures-day"]')).toHaveLength(7)
    expect(w.findAll('[data-testid="measures-day-label"]').map((l) => l.text())).toEqual(['Sat', 'Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri'])
  })

  it('a day with no finished run shows a baseline tick, not a gap', async () => {
    const w = await mountTab()
    const days = w.findAll('[data-testid="measures-day"]')
    expect(days[1].find('[data-testid="measures-day-none"]').exists()).toBe(true)
    expect(days[1].find('[data-testid="measures-day-bar"]').exists()).toBe(false)
    expect(w.findAll('[data-testid="measures-day-bar"]')).toHaveLength(5)
    expect(w.findAll('[data-testid="measures-day-none"]')).toHaveLength(2)
  })

  it('values over the tallest and the latest bar only', async () => {
    const w = await mountTab()
    expect(w.findAll('[data-testid="measures-day-value"]').map((v) => v.text())).toEqual(['90s', '20s'])
  })

  it('the version label sits inside the plot: written leftwards from a mark near the right edge', async () => {
    const w = await mountTab()
    const label = w.get('[data-testid="measures-version-label"]')
    expect(label.text()).toBe('Version 2')
    expect(label.classes()).toContain('right-1/2')
    expect(label.classes()).not.toContain('left-1/2')
    const early = await mountTab([DAY('2026-12-05', 'Sat', 30, 1), ...WEEK.slice(1)])
    expect(early.get('[data-testid="measures-version-label"]').classes()).toContain('left-1/2')
  })

  it('AI cost says "No AI steps" when none of the steps is AI', async () => {
    const w = await mountTab()
    expect(w.get('[data-testid="tile-cost"]').text()).toContain('No AI steps')
    expect(w.get('[data-testid="tile-cost"]').text()).not.toContain('Not recorded')
  })

  it('shows ai_cost.text over any figure worked out on the page', async () => {
    const body = BODY(WEEK)
    setReader({ measures: async () => ({ ...body, ai_cost: { cost: null, text: 'No AI steps' }, steps: [{ key: 'a', name: 'A', kind: 'ai', cost: 1 }] }) })
    const w = mount(WorkflowMeasuresTab, { props: { slug: 's', wf: { version_no: 2 } } })
    await flushPromises()
    expect(w.get('[data-testid="tile-cost"]').text()).toContain('No AI steps')
    expect(w.get('[data-testid="tile-cost"]').text()).not.toContain('$1.00')
  })
})

describe('F7 — the flow diagram fits seven columns', () => {
  const chain = (n) => Array.from({ length: n }, (_, i) => ({
    key: `k${i}`, name: `Step ${i + 1}`, agent: 'ruby', kind: 'ai', after: i ? [`k${i - 1}`] : [],
  }))
  // The canvas width at 1440 wide: max-w-6xl page (1152) less the page and card padding.
  function sized(width) {
    return class {
      constructor(cb) { this.cb = cb }
      observe(el) { this.cb([{ contentRect: { width } }], this); void el }
      unobserve() {}
      disconnect() {}
    }
  }
  const innerWidth = (w) => parseFloat(w.get('[data-testid="workflow-flow-canvas"] > div').element.style.width)

  it('at 1440 wide, seven columns fit the card without scrolling', async () => {
    const prev = globalThis.ResizeObserver
    globalThis.ResizeObserver = sized(1072)
    try {
      const w = mount(WorkflowFlowDiagram, { props: { steps: chain(7) } })
      await flushPromises()
      expect(innerWidth(w)).toBeLessThanOrEqual(1072)
      expect(w.findAll('[data-testid="workflow-step"]')).toHaveLength(7)
    } finally {
      globalThis.ResizeObserver = prev
    }
  })

  it('a narrow canvas (assistant panel open) keeps a readable card and scrolls', async () => {
    const prev = globalThis.ResizeObserver
    globalThis.ResizeObserver = sized(700)
    try {
      const w = mount(WorkflowFlowDiagram, { props: { steps: chain(7) } })
      await flushPromises()
      expect(innerWidth(w)).toBeGreaterThan(700)
      const card = parseFloat(w.findAll('[data-testid="workflow-step"]')[0].element.parentElement.style.width)
      expect(card).toBeGreaterThanOrEqual(128)
    } finally {
      globalThis.ResizeObserver = prev
    }
  })
})
