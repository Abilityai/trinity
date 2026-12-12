// @vitest-environment jsdom
/**
 * The six workflow screens after the redesign pass (chain-ent1549, mockups v2),
 * mounted: one test per page for the drawn shape. Picture first (a number has a
 * short label, its sentence is a `title`), one grid (one-line rows), and people
 * and agents as an avatar with a short name (the part of an email before `@`).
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
import { useAuthStore } from '../../src/stores/auth'
import WorkflowSetupTab from '../../src/views/enterprise/workflows/WorkflowSetupTab.vue'
import WorkflowMeasuresTab from '../../src/views/enterprise/workflows/WorkflowMeasuresTab.vue'
import { setReader, useWorkflowsStore } from '../../src/stores/workflows'

const stubs = { NavBar: true, 'router-link': RouterLinkStub, RouterLink: RouterLinkStub }

beforeEach(() => {
  setActivePinia(createPinia())
  route.params = {}
})

describe('1 — All workflows', () => {
  const ITEM = {
    id: 'wf-1', slug: 'release-note', name: 'Release note', status: 'active', status_text: 'Active: runs start.',
    saved_by_email: 'dana@example.com', saved_by_text: 'Saved by dana@example.com.',
    steps: [
      { name: 'Draft', kind: 'ai', kind_label: 'AI' },
      { name: 'Count', kind: 'script', kind_label: 'Script' },
      { name: 'Approve', kind: 'person', kind_label: 'Person' },
    ],
    agents: ['ruby', 'sage', 'piper', 'quinn', 'zed'], open_runs: 3, waiting_on_person: 3,
    last_run: { label: 'Run 28', state: 'running', display_state: 'waiting_on_person', state_text: 'Waiting for a person', at_text: 'Today 00:39' },
    right_first_time: { share: 0.95, text: '95% of the 20 runs finished with no retry.' },
  }
  const QUIET = { ...ITEM, slug: 'weekly', name: 'Weekly numbers', status: 'paused', status_text: 'Paused', agents: ['piper'],
    open_runs: 0, waiting_on_person: 0, last_run: null, right_first_time: { share: null, text: 'No runs yet.' } }

  it('one-line rows: state dot by the name, icon strip, avatar stack, waiting chip, last-run dot, right-first-time bar', async () => {
    setReader({ list: async () => ({ workflows: [ITEM, QUIET] }) })
    const w = mount(WorkflowsList, { global: { stubs } })
    await flushPromises()
    expect(w.get('[data-testid="workflow-count"]').text()).toBe('2')
    const [row, quiet] = w.findAll('[data-testid="workflow-row"]')
    // State is the dot by the name; no State or Saved by column.
    const heads = w.findAll('thead th').map((t) => t.text())
    expect(heads).toEqual(['Workflow', 'Steps', 'Agents', 'Open', 'Waiting', 'Last run', 'Right first time'])
    expect(row.get('[data-testid="workflow-status-dot"]').attributes('title')).toBe('Active: runs start.')
    expect(row.get('[data-testid="workflow-status-dot"]').classes().join(' ')).toContain('status-success')
    expect(quiet.get('[data-testid="workflow-status-dot"]').classes().join(' ')).toContain('status-warning')
    // Steps: one icon per step, the name and kind in the title.
    const icons = row.findAll('[data-testid="workflow-step-strip"] [data-testid="workflow-kind-icon"]')
    expect(icons.map((i) => i.attributes('title'))).toEqual(['Draft: AI', 'Count: Script', 'Approve: Person'])
    // Agents: avatars, at most four, then +N; names in the title.
    const avatars = row.findAll('[data-testid="workflow-agents"] [data-testid="workflow-person"]')
    expect(avatars).toHaveLength(4)
    expect(row.get('[data-testid="workflow-agents"]').text()).toContain('+1')
    // Waiting chip; an en dash where nothing waits.
    expect(row.get('[data-testid="workflow-waiting"]').text()).toBe('3')
    expect(quiet.find('[data-testid="workflow-waiting"]').exists()).toBe(false)
    expect(quiet.findAll('td')[4].text()).toBe('–')
    // Last run: a state dot, the label and the time.
    expect(row.get('[data-testid="workflow-last-run-state"]').classes().join(' ')).toContain('status-urgent')
    expect(row.get('[data-testid="workflow-last-run"]').text()).toMatch(/Run 28\s*Today 00:39/)
    // Right first time: a bar and the number; the sentence is the title.
    expect(row.get('[data-testid="workflow-rft"]').text()).toBe('95%')
    expect(row.findAll('td')[6].attributes('title')).toBe('95% of the 20 runs finished with no retry.')
    expect(quiet.get('[data-testid="workflow-rft"]').text()).toBe('–')
    // No sentence on the page: no saved-by, no description.
    expect(w.text()).not.toContain('Saved by')
    expect(w.text()).not.toContain('Repeatable work')
  })
})

// --- a workflow body as the overview read gives it ---------------------------------------------
const STEPS = [
  { key: 'a', name: 'Draft the note', agent: 'ruby', playbook_name: 'Draft note', kind: 'ai', kind_label: 'AI', after: [], after_names: [], open_runs: 0 },
  { key: 'b', name: 'Approve', agent: 'piper', kind: 'person', kind_label: 'Person', after: ['a'], after_names: ['Draft the note'], open_runs: 2,
    approval: { text: 'The primary of piper decides; today that is admin@example.com.', deciders_email: ['admin@example.com'], rule_text: 'The person who started a run may not approve it.' } },
  { key: 'c', name: 'Publish', agent: 'piper', playbook_name: 'Ship note', kind: 'script', kind_label: 'Script', after: ['b'], after_names: ['Approve'], open_runs: 0,
    irreversible: true, irreversible_text: 'Cannot be undone. Runs once.' },
]
const TILES = [
  { key: 'open_runs', label: 'Open runs', value: 2, limit: 3, text: '2 of 3 allowed', detail: '1 more can start before starts queue.' },
  { key: 'waiting_on_person', label: 'Waiting on a person', value: 2, text: '2', detail: 'Oldest has waited 13h.' },
  { key: 'completed', label: 'Completed, 7 days', value: 20, text: '20', detail: '0 stopped, 0 rejected.' },
  { key: 'right_first_time', label: 'Right first time', value: 0.95, text: '95%', detail: '95% of the 20 runs…' },
  { key: 'typical_time', label: 'Typical time, start to finish', value: 127, text: '2m 07s', detail: 'The middle of the 20 runs…' },
]
const RUNS = [
  { id: 'r28', run_no: 28, label: 'Run 28', state: 'running', display_state: 'waiting_on_person', state_text: 'Waiting for a person',
    started_by_email: 'dana@example.com', started_at_text: 'Today 00:39', seconds_text: '9h 03m', at_step: { key: 'b', name: 'Approve' } },
  { id: 'r25', run_no: 25, label: 'Run 25', state: 'completed', state_text: 'Completed', started_by_email: 'dana@example.com', seconds_text: '1m 31s' },
]
const OVERVIEW = () => ({ id: 'wf-1', slug: 'release-note', name: 'Release note', status: 'active', status_text: 'Active: runs start.',
  version_no: 2, schedule_text: 'Starts by hand or by an agent; no schedule.', steps: STEPS, tiles: TILES, summary_text: '3 steps.',
  may: { start: true, pause: true }, limits: { open_runs: 3 }, recent_runs: RUNS })

describe('2 — Flow', () => {
  it('a strip of five numbers with the sentences as titles; boxes with icon, name and avatar; bubble, lock, inspector, one-line runs', async () => {
    route.params = { slug: 'release-note' }
    useAuthStore().user = { email: 'dana@example.com' }
    setReader({ workflow: async () => OVERVIEW() })
    const w = mount(WorkflowDetail, { global: { stubs } })
    await flushPromises()
    // Header: a state dot and a version; no sentence.
    expect(w.get('[data-testid="workflow-status"]').text()).toBe('Active')
    expect(w.text()).not.toContain('Saved by')
    expect(w.text()).not.toContain('People watch and approve')
    // The strip.
    const tiles = w.findAll('[data-testid="workflow-tile"]')
    expect(tiles.map((t) => t.get('[data-testid="workflow-tile-value"]').text())).toEqual(['2 / 3', '2', '20', '95%', '2m 07s'])
    expect(tiles.map((t) => t.attributes('title'))).toEqual(TILES.map((t) => t.detail))
    expect(tiles[1].text()).toContain('13h') // the oldest wait, a chip by the number
    expect(tiles[4].text()).toContain('Typical time')
    // Boxes: kind icon, name, avatar with the short name (full address in the title).
    const canvas = w.get('[data-testid="workflow-flow-canvas"]')
    const approve = canvas.findAll('[data-testid="workflow-step"]').find((c) => c.text().includes('Approve'))
    expect(approve.get('[data-testid="workflow-step-kind"]').attributes('data-kind')).toBe('person')
    expect(approve.get('[data-testid="workflow-person"]').text()).toBe('Aadmin')
    expect(approve.get('[data-testid="workflow-person"]').attributes('title')).toBe('admin@example.com')
    expect(approve.get('[data-testid="workflow-step-pill"]').text()).toBe('2')
    expect(canvas.findAll('[data-testid="workflow-step-irreversible"]')).toHaveLength(1)
    expect(w.get('[data-testid="workflow-kind-legend"]').text()).toMatch(/Script.*AI.*Person decides.*Cannot be undone/s)
    // Inspector: decides / after / unlocks, and the one line for a viewer who started a waiting run.
    const sel = w.get('[data-testid="workflow-selected-step"]')
    expect(sel.get('[data-testid="workflow-selected-who"]').text()).toContain('admin')
    expect(sel.text()).toContain('Draft the note')
    expect(sel.get('[data-testid="workflow-selected-unlocks"]').text()).toContain('Publish')
    expect(sel.get('[data-testid="workflow-selected-starter"]').text()).toBe('You started Run 28; someone else approves it.')
    // Recent runs: one row each, a starter avatar with the short name.
    const rows = w.findAll('[data-testid="workflow-recent-run"]')
    expect(rows).toHaveLength(2)
    expect(rows[0].text()).toMatch(/Run 28.*dana.*Waiting for a person.*Approve.*9h 03m/s)
    expect(rows[0].text()).not.toContain('@')
  })
})

describe('5 — Measures', () => {
  const BODY = {
    period_text: 'The last 30 days.', lead_time: { enough: true, median_text: '2m 07s', p90_text: '4m 23s', text: 'x' },
    right_first_time: { share: 0.95, text: '95% of the 20 runs…' },
    counts: { started: 28, finished: 20, text: 'In the last 30 days, 28 runs started: 20 finished.' },
    ai_cost: { text: '$14.00' }, longest_wait: { text: 'Runs waited longest on a person at Approve.' },
    steps: [
      { key: 'a', name: 'Draft the note', kind: 'ai', kind_label: 'AI', times_run: 28, typical_seconds: 24, typical_text: '24s', retries: 1, cost: 4.73, cost_text: '$4.73' },
      { key: 'b', name: 'Approve', kind: 'person', kind_label: 'Person', times_run: 27, typical_seconds: 93, typical_text: '1m 33s', retries: 0, cost: null, cost_text: 'No cost: a person decides.' },
      { key: 'c', name: 'Publish', kind: 'script', kind_label: 'Script', times_run: 20, typical_seconds: 0, typical_text: 'under 0.1s', retries: 0, cost: null, cost_text: 'Not counted: a script step.' },
    ],
    per_day: [{ date: '2026-12-12', label: '12 Dec', runs: 3, typical_seconds: 127, typical_text: '2m 07s', version_no: 2, text: 'x' }],
  }
  it('controls first; a five-number strip with the sentences as titles; kind icons on bars and rows; an en dash where nothing applies', async () => {
    setReader({ measures: async () => BODY })
    const w = mount(WorkflowMeasuresTab, { props: { slug: 'release-note', wf: { version_no: 2 } } })
    await flushPromises()
    const ids = ['tile-typical', 'tile-p90', 'tile-rft', 'tile-runs', 'tile-cost']
    const cells = ids.map((id) => w.get(`[data-testid="${id}"]`))
    expect(cells.map((c) => c.find('p').text())).toEqual(['2m 07s', '4m 23s', '95%', '2820 finished', '$14.00'])
    expect(cells[3].attributes('title')).toBe(BODY.counts.text)
    expect(cells[2].attributes('title')).toBe('95% of the 20 runs…')
    // No explanatory sentence drawn: the period, the longest wait and the token note are titles / screen-reader text.
    expect(w.get('[data-testid="measures-period-text"]').classes()).toContain('sr-only')
    expect(w.get('[data-testid="measures-longest-wait"]').classes()).toContain('sr-only')
    const bars = w.findAll('[data-testid="measures-step-bar"]')
    expect(bars.map((b) => b.get('[data-testid="workflow-kind-icon"]').attributes('data-kind'))).toEqual(['ai', 'person', 'script'])
    const rows = w.findAll('[data-testid="measures-row"]')
    expect(rows.map((r) => r.findAll('td').map((td) => td.text()))).toEqual([
      ['AIDraft the note', '28', '24s', '1', '$4.73'],
      ['PersonApprove', '27', '1m 33s', '–', '–'],
      ['ScriptPublish', '20', 'under 0.1s', '0', '–'],
    ])
    expect(w.get('[data-testid="measures-day-chart"]').text()).toContain('Version 2 since 12 Dec')
  })
})

describe('6 — Setup', () => {
  const BODY = (may_do) => ({
    describes_version_no: 2, read_only_text: 'Read-only. To change it, ask an agent.', schedule: null,
    schedule_text: 'Starts by hand or by an agent; no schedule.',
    limits: { open_runs: 3, waiting_approvals: 3, starts: { count: 20, per: 'hour' } },
    limits_text: 'At most 3 open runs; more starts wait in a queue. At most 3 runs waiting on a person. At most 20 starts in an hour.',
    steps: STEPS,
    versions: [
      { version_no: 2, current: true, state_text: 'In use', saved_by_email: 'admin@example.com', saved_at_text: 'Yesterday 19:04',
        accepted_by_email: ['admin@example.com'], changes: ['Added Approve.', 'Renamed Draft.'], change_text: 'Added Approve. Renamed Draft.' },
      { version_no: 1, current: false, state_text: 'Replaced', saved_by_email: 'admin@example.com', saved_at_text: 'Yesterday 15:08', changes: [], change_text: 'First version.' },
    ],
    may_do,
  })
  const ALLOWED = (i) => ({ step: `S${i}`, state: 'approved', state_text: 'Allowed', text: `agent may run only its skill ${i}.` })
  async function mountSetup(body) {
    useWorkflowsStore().setup = { data: body, hasLoaded: true, loading: false, error: null }
    const w = mount(WorkflowSetupTab, { props: { slug: 'release-note' }, global: { stubs } })
    await flushPromises()
    return w
  }

  it('a four-number limits strip; boxes name the skill; versions fold their changes; permissions are one line', async () => {
    const w = await mountSetup(BODY([ALLOWED(1), ALLOWED(2), ALLOWED(3)]))
    const limits = ['starts', 'open', 'waiting', 'per'].map((k) => w.get(`[data-testid="workflow-setup-limit-${k}"]`))
    expect(limits.map((l) => l.text())).toEqual(['By handHow a run starts', '3Open runs at most', '3Waiting on a person at most', '20Starts an hour at most'])
    expect(limits[0].attributes('title')).toBe('Starts by hand or by an agent; no schedule.')
    expect(limits[1].attributes('title')).toContain('At most 3 open runs')
    const subs = w.findAll('[data-testid="workflow-flow-canvas"] [data-testid="workflow-step-sub"] > span.truncate').map((x) => x.text())
    expect(subs).toEqual(['Draft note', 'The primary of piper decides; today that is admin@example.com.', 'Ship note'])
    const [v2, v1] = w.findAll('[data-testid="workflow-setup-version"]')
    expect(v2.text()).toMatch(/Version 2\s*Current\s*Yesterday 19:04/)
    expect(v2.text()).toMatch(/admin\s*saved and accepted/)
    expect(v2.text()).not.toContain('@')
    expect(v2.get('[data-testid="workflow-setup-changes-toggle"]').text()).toBe('2 steps changed')
    expect(v1.text()).toMatch(/admin\s*saved/)
    expect(v1.text()).toContain('First version.')
    expect(w.get('[data-testid="workflow-setup-may-do-line"]').text()).toBe('All 3 steps are allowed')
    expect(w.find('[data-testid="workflow-setup-may-do"]').exists()).toBe(false)
    await w.get('[data-testid="workflow-setup-may-do-toggle"]').trigger('click')
    expect(w.findAll('[data-testid="workflow-setup-may-do"] li')).toHaveLength(3)
  })

  it('a step that is not allowed shows open under the line', async () => {
    const w = await mountSetup(BODY([ALLOWED(1), { step: 'S2', state: 'pending', state_text: 'Waiting for a decision', text: 'piper may run only Ship note.' }]))
    expect(w.get('[data-testid="workflow-setup-may-do-line"]').text()).toBe('1 of 2 steps not allowed yet')
    const open = w.findAll('[data-testid="workflow-setup-may-do"] li').map((l) => l.text())
    expect(open).toEqual(['piper may run only Ship note.Waiting for a decision'])
  })
})
