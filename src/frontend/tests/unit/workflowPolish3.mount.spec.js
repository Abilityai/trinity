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

describe('P1 — run page Steps table (redesign: one-line rows, the decision beside them)', () => {
  it('Steps are one-line rows with a state icon and a chevron; the decision card and Activity sit in the right column', async () => {
    const w = await mountRun(RUN())
    const rows = w.findAll('[data-testid="run-step-row"]')
    expect(rows.map((r) => r.get('[data-testid="run-step-state"]').attributes('data-state'))).toEqual(['done', 'waiting', 'not_started'])
    expect(rows[2].classes()).toContain('opacity-50')
    expect(rows.every((r) => r.find('[data-testid="run-step-open"]').exists())).toBe(true)
    expect(rows[0].get('[data-testid="run-step-cost"]').text()).toBe('$0.04')
    expect(rows[1].get('[data-testid="run-step-cost"]').attributes('title')).toBe('No cost: a person decides.')
    const aside = w.get('[data-testid="run-aside"]')
    expect(aside.find('[data-testid="run-waiting-on-you"]').exists()).toBe(true)
    expect(aside.find('[data-testid="run-record"]').exists()).toBe(true)
    await rows[0].get('[data-testid="run-step-open"]').trigger('click')
    await flushPromises()
    expect(w.get('[data-testid="run-step-panel"]').findComponent(RouterLinkStub).props('to')).toBe('/agents/ruby/executions/e1')
    w.unmount()
  })





})

// --- P2 ---------------------------------------------------------------------------------
function boardWith(n, open = []) {
  const steps = Array.from({ length: n }, (_, i) => ({ key: `k${i}`, name: `Step ${i}`, agent: `agent-${i}`, kind: 'ai', kind_label: 'AI' }))
  const store = useWorkflowsStore()
  store.board = { data: { open, ended: [], queue_text: '' }, hasLoaded: true, loading: false, error: null }
  store.boardSlug = 's'
  return mount(WorkflowBoardTab, { props: { wf: { steps }, slug: 's' }, global: { stubs } })
}

describe('P2 — board columns (redesign: empty columns collapse to strips)', () => {
  const RUN = (no, key) => ({ run_no: no, label: `Run ${no}`, state: 'running', state_text: 'Running', started_by_email: 'dana@example.com',
    at_step: { key, name: 'x', seconds_text: '9h 03m', step_state: 'dispatched' } })
  it('a column with no run is a thin strip: kind icon, 0 and the name written vertically', () => {
    const w = boardWith(7)
    const cols = w.findAll('[data-testid="workflow-board-column"]')
    expect(cols).toHaveLength(8)
    for (const col of cols) {
      expect(col.attributes('data-empty')).toBe('true')
      expect(col.classes()).toEqual(expect.arrayContaining(['w-12', 'flex-none']))
      expect(col.text()).toContain('0')
      expect(col.get('h3').classes()).toContain('[writing-mode:vertical-rl]')
    }
    expect(w.get('[data-testid="workflow-board"]').classes()).toContain('overflow-x-auto')
  })

  it('columns with runs share the width; the header is kind icon, name, the agent as an avatar and the count', () => {
    const w = boardWith(3, [RUN(28, 'k1'), RUN(27, 'k1'), RUN(26, 'k2')])
    const cols = w.findAll('[data-testid="workflow-board-column"]')
    expect(cols.map((c) => c.attributes('data-empty') || 'runs')).toEqual(['true', 'true', 'runs', 'runs'])
    expect(cols[2].classes()).toContain('flex-1')
    expect(cols[2].get('h3').text()).toBe('Step 1')
    const meta = cols[2].get('[data-testid="workflow-board-column-meta"]')
    expect(meta.attributes('title')).toBe('agent-1')
    const card = cols[2].findAll('[data-testid="workflow-board-card"]')[0]
    expect(card.text()).toMatch(/Run 28\s*9h 03m\s*D\s*dana/)
    expect(card.text()).not.toContain('@')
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
  it('is a count bubble on the top-right corner of the card, its sentence the title (redesign)', () => {
    const w = mount(WorkflowFlowDiagram, { props: { steps: FLOW, pills: { b: { text: '1', tone: 'urgent', title: '1 waiting' } } } })
    const pill = w.get('[data-testid="workflow-flow-canvas"] [data-testid="workflow-step-pill"]')
    expect(pill.classes()).toEqual(expect.arrayContaining(['absolute', '-top-2.5', '-right-2.5', 'rounded-full']))
    expect(pill.classes().join(' ')).toContain('bg-status-urgent-600')
    expect(pill.text()).toBe('1')
    expect(pill.attributes('title')).toBe('1 waiting')
  })

  it('the corner bubble needs no extra room above the first row', () => {
    const top = (w) => parseInt(w.get('[data-testid="workflow-flow-canvas"]').findAll('.absolute')
      .find((n) => n.find('[data-testid="workflow-step"]').exists()).element.style.top, 10)
    const withPill = mount(WorkflowFlowDiagram, { props: { steps: FLOW, pills: { b: { text: '1' } } } })
    const without = mount(WorkflowFlowDiagram, { props: { steps: FLOW } })
    expect(top(withPill)).toBe(top(without))
  })
})
