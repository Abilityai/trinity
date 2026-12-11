// @vitest-environment jsdom
/**
 * trinity-enterprise#1639, third polish round (seen at 1440 wide, 1104px content), mounted:
 *   P1 run page: the Steps table is full width; with a `decision` the approval card and
 *      the Record sit side by side ABOVE it, without one the Record sits below; the
 *      column widths; Cost is the amount for an AI step and "None" (server sentence as
 *      title) otherwise; the waiting State badge reads "Waiting" and cannot wrap;
 *      "See the work" cannot wrap;
 *   P2 board: up to eight columns share the width (min 128px), more scroll; the column
 *      header carries the kind chip and the agent on one compact line;
 *   P3 measures: past eight days every other day is labelled, always the last;
 *   P4 flow diagram: the count pill sits above the card's top edge on its right half,
 *      on an opaque backing, with canvas room kept for it.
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
import WorkflowBoardTab from '../../src/views/enterprise/workflows/WorkflowBoardTab.vue'
import WorkflowMeasuresTab from '../../src/views/enterprise/workflows/WorkflowMeasuresTab.vue'
import WorkflowFlowDiagram from '../../src/components/workflows/WorkflowFlowDiagram.vue'
import { setReader, useWorkflowsStore } from '../../src/stores/workflows'

const stubs = { NavBar: true, 'router-link': RouterLinkStub, RouterLink: RouterLinkStub }

beforeEach(() => {
  setActivePinia(createPinia())
  route.params = {}
})

// --- P1 ---------------------------------------------------------------------------------
const STEPS = [
  { key: 'st_draft', name: 'Draft the note', agent: 'ruby', kind: 'ai', kind_label: 'AI', after: [] },
  { key: 'st_approve', name: 'Sign off', agent: 'corbin', kind: 'person', kind_label: 'Person', after: ['st_draft'] },
  { key: 'st_publish', name: 'Publish', agent: 'corbin', kind: 'script', kind_label: 'Script', after: ['st_approve'] },
]
const PAGE_STEPS = [
  { key: 'st_draft', name: 'Draft the note', who: 'ruby', kind: 'ai', kind_label: 'AI', state: 'accepted', state_text: 'Done',
    tries: 1, seconds_text: '1m', result_text: 'Produced 2 fields.', cost_text: '$0.04', execution: { link: '/agents/ruby/executions/e1' } },
  { key: 'st_approve', name: 'Sign off', who: 'The primary of corbin', kind: 'person', kind_label: 'Person', state: 'awaiting_approval',
    state_text: 'Waiting for a person to approve', tries: 0, seconds_text: '4m', result_text: 'Waiting for a person to approve.', cost_text: 'No cost: a person decides.' },
  { key: 'st_publish', name: 'Publish', who: 'corbin', kind: 'script', kind_label: 'Script', state: 'pending', state_text: 'Not reached yet',
    tries: 0, result_text: 'Not reached yet.', cost_text: 'No cost: a script.' },
]
const RUN = (over = {}) => ({
  run_no: 44, state: 'running', state_text: 'Waiting for a person', title: 'Run 44', workflowName: 'Release note',
  steps: STEPS, pageSteps: PAGE_STEPS, states: {}, may: { approve: true, reject: true }, may_text: {},
  waits_for: { kind: 'person', keys: ['st_approve'], text: 'Waiting on the approver.' }, stop_line: null,
  decision: { key: 'st_approve', title: 'Decide: Sign off', text: 'Approving lets Publish run.', may_decide: true },
  header: {}, ...over,
})
async function mountRun(run) {
  route.params = { slug: 'release-note-x1', runNo: '44' }
  setReader({ run: async () => run, events: async () => ({ events: [] }), step: async () => ({}) })
  const w = mount(WorkflowRun, { global: { stubs }, attachTo: document.body })
  await flushPromises()
  return w
}
const follows = (a, b) => Boolean(a.element.compareDocumentPosition(b.element) & Node.DOCUMENT_POSITION_FOLLOWING)

describe('P1 — run page Steps table', () => {
  it('with a decision: approval card and Record side by side, both ABOVE the full-width Steps table', async () => {
    const w = await mountRun(RUN())
    const aside = w.get('[data-testid="run-aside"]')
    const table = w.get('[data-testid="run-steps"]')
    expect(aside.find('[data-testid="run-waiting-on-you"]').exists()).toBe(true)
    expect(aside.find('[data-testid="run-record"]').exists()).toBe(true)
    expect(aside.classes()).toContain('lg:grid-cols-2')
    expect(follows(aside, table)).toBe(true)
    // The table is no longer inside a two-of-three column.
    expect(w.find('.lg\\:col-span-2 [data-testid="run-steps"]').exists()).toBe(false)
    w.unmount()
  })

  it('without a decision: the Record sits BELOW the Steps table', async () => {
    const w = await mountRun(RUN({ decision: null, waits_for: null, may: {} }))
    const table = w.get('[data-testid="run-steps"]')
    const record = w.get('[data-testid="run-record"]')
    expect(follows(table, record)).toBe(true)
    w.unmount()
  })

  it('the header cells carry the agreed percent widths', async () => {
    const w = await mountRun(RUN())
    const widths = w.get('[data-testid="run-steps"]').findAll('th').map((th) => [th.text(), th.element.style.width])
    expect(widths).toEqual([
      ['Step', '16%'], ['Who', '15%'], ['Kind', '7%'], ['State', '16%'], ['Tries', '5%'],
      ['Time', '7%'], ['Result', '20%'], ['Cost', '7%'], ['Detail', '7%'],
    ])
    w.unmount()
  })

  it('Cost: the amount for an AI step, "None" with the server sentence as title for person and script steps', async () => {
    const w = await mountRun(RUN())
    const cells = w.findAll('[data-testid="run-step-cost"]')
    expect(cells.map((c) => c.text())).toEqual(['$0.04', 'None', 'None'])
    expect(cells[0].attributes('title')).toBeUndefined()
    expect(cells[1].attributes('title')).toBe('No cost: a person decides.')
    expect(cells[2].attributes('title')).toBe('No cost: a script.')
    expect(cells[2].classes()).toContain('whitespace-nowrap')
    w.unmount()
  })

  it('State: the waiting badge reads "Waiting", never wraps or overflows; the sentence stays in Result', async () => {
    const w = await mountRun(RUN())
    const rows = w.findAll('[data-testid="run-step-row"]')
    const state = rows[1].get('[data-testid="run-step-state"]')
    expect(state.text()).toBe('Waiting')
    expect(state.attributes('title')).toBe('Waiting for a person to approve')
    expect(state.classes()).toContain('overflow-hidden')
    const badge = state.get('span')
    expect(badge.classes()).toEqual(expect.arrayContaining(['whitespace-nowrap', 'max-w-full', 'overflow-hidden']))
    expect(rows[1].text()).toContain('Waiting for a person to approve.')
    expect(rows[0].get('[data-testid="run-step-state"]').text()).toBe('Done')
    w.unmount()
  })

  it('"See the work" cannot wrap and is not clipped by its cell', async () => {
    const w = await mountRun(RUN())
    const cell = w.findAll('[data-testid="run-step-detail"]')[0]
    expect(cell.classes()).toEqual(expect.arrayContaining(['whitespace-nowrap', 'overflow-visible']))
    const link = cell.get('[data-testid="run-step-work"]')
    expect(link.text()).toBe('See the work')
    expect(link.classes()).toContain('whitespace-nowrap')
    w.unmount()
  })
})

// --- P2 ---------------------------------------------------------------------------------
function boardWith(n) {
  const steps = Array.from({ length: n }, (_, i) => ({ key: `k${i}`, name: `Step ${i}`, agent: `agent-${i}`, kind: 'ai', kind_label: 'AI' }))
  const store = useWorkflowsStore()
  store.board = { data: { open: [], ended: [], queue_text: '' }, hasLoaded: true, loading: false, error: null }
  store.boardSlug = 's'
  return mount(WorkflowBoardTab, { props: { wf: { steps }, slug: 's' }, global: { stubs } })
}

describe('P2 — board columns', () => {
  it('up to eight columns share the width equally (min 128px): no fixed column width', () => {
    const w = boardWith(7) // + the waiting column = 8
    const grid = w.get('[data-testid="workflow-board-grid"]')
    expect(grid.element.style.gridTemplateColumns).toBe('repeat(8, minmax(128px, 1fr))')
    expect(grid.classes()).not.toContain('min-w-max')
    for (const col of w.findAll('[data-testid="workflow-board-column"]')) {
      expect(col.classes()).not.toContain('w-56')
      expect(col.classes()).toContain('min-w-0')
    }
  })

  it('beyond eight columns, fixed-width columns that scroll inside the board region', () => {
    const w = boardWith(9)
    expect(w.get('[data-testid="workflow-board-grid"]').element.style.gridTemplateColumns).toBe('repeat(10, 176px)')
    expect(w.get('[data-testid="workflow-board"]').classes()).toContain('overflow-x-auto')
  })

  it('column header: name, then the kind chip and the agent on one compact line', () => {
    const w = boardWith(2)
    const col = w.findAll('[data-testid="workflow-board-column"]')[1]
    expect(col.get('h3').text()).toBe('Step 0')
    const meta = col.get('[data-testid="workflow-board-column-meta"]')
    expect(meta.text()).toContain('AI')
    expect(meta.text()).toContain('agent-0')
    expect(meta.classes()).toContain('flex')
  })
})

// --- P3 ---------------------------------------------------------------------------------
describe('P3 — measures day labels', () => {
  const DAY = (i) => ({ date: `2026-11-${String(i + 1).padStart(2, '0')}`, label: `D${i + 1}`, runs: 1, typical_seconds: 10, typical_text: '10s', version_no: null, text: 'x' })
  const BODY = (n) => ({
    days: n, period_text: 'x', lead_time: { enough: false, text: 'Too few.' }, counts: { started: 1, text: 'x' }, right_first_time: {},
    steps: [], longest_wait: { text: 'x' }, per_day: Array.from({ length: n }, (_, i) => DAY(i)),
  })
  async function labels(n) {
    setReader({ measures: async () => BODY(n) })
    const w = mount(WorkflowMeasuresTab, { props: { slug: 's', wf: { version_no: 1 } } })
    await flushPromises()
    return w.findAll('[data-testid="measures-day-label"]').map((s) => s.text())
  }

  it('eight days or fewer: every day labelled', async () => {
    expect(await labels(8)).toEqual(['D1', 'D2', 'D3', 'D4', 'D5', 'D6', 'D7', 'D8'])
  })

  it('more than eight days: every other day, always the last, one slot per day kept', async () => {
    const shown = await labels(9)
    expect(shown).toEqual(['D1', '', 'D3', '', 'D5', '', 'D7', '', 'D9'])
    const ten = await labels(10)
    expect(ten).toHaveLength(10)
    expect(ten[9]).toBe('D10')
    expect(ten[8]).toBe('')
    ten.forEach((t, i) => { if (t && i < 9) expect(ten[i + 1]).toBe('') })
  })
})

// --- P4 ---------------------------------------------------------------------------------
describe('P4 — flow diagram count pill', () => {
  const FLOW = [
    { key: 'a', name: 'Draft', agent: 'ruby', kind: 'ai' },
    { key: 'b', name: 'Sign off', agent: 'corbin', kind: 'person', approval: true, after: ['a'] },
  ]
  it('sits fully above the card edge, centred on the right half, on an opaque backing', () => {
    const w = mount(WorkflowFlowDiagram, { props: { steps: FLOW, pills: { b: { text: '1 waiting', tone: 'urgent' } } } })
    const pill = w.get('[data-testid="workflow-flow-canvas"] [data-testid="workflow-step-pill"]')
    expect(pill.classes()).toEqual(expect.arrayContaining(['bottom-full', 'left-1/2', 'w-1/2', 'justify-center']))
    expect(pill.classes()).not.toContain('-top-3')
    const backing = pill.get('[data-testid="workflow-step-pill-backing"]')
    expect(backing.classes()).toEqual(expect.arrayContaining(['bg-white', 'dark:bg-gray-800', 'rounded-full']))
    expect(backing.text()).toBe('1 waiting')
  })

  it('keeps room above the first row for the pill, and none when there is no pill', () => {
    const top = (w) => parseInt(w.get('[data-testid="workflow-flow-canvas"]').findAll('.absolute')
      .find((n) => n.find('[data-testid="workflow-step"]').exists()).element.style.top, 10)
    const withPill = mount(WorkflowFlowDiagram, { props: { steps: FLOW, pills: { b: { text: '1 running' } } } })
    const without = mount(WorkflowFlowDiagram, { props: { steps: FLOW } })
    // Same layout, same first card: only the pill room differs.
    expect(top(withPill) - top(without)).toBe(14)
    const inner = (w) => parseInt(w.get('[data-testid="workflow-flow-inner"]').element.style.height, 10)
    expect(inner(withPill) - inner(without)).toBe(14)
  })
})
