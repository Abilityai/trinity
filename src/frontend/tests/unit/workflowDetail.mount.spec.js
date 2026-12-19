// @vitest-environment jsdom
/**
 * trinity-enterprise#1551 — one workflow: the header with Start / Pause /
 * Resume gated on `may`, a refusal in the server's sentence, and the Flow,
 * Board and Setup tabs, each in loading, failed, empty and ready. Nothing
 * rendered is a key, slug, id or code.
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
const route = reactive({ params: { slug: 'release-note-x1' } })
vi.mock('vue-router', async (orig) => ({ ...(await orig()), useRoute: () => route }))

import WorkflowDetail from '../../src/views/enterprise/workflows/WorkflowDetail.vue'
import { setReader } from '../../src/stores/workflows'

const stubs = { NavBar: true, 'router-link': RouterLinkStub, RouterLink: RouterLinkStub }
const mountView = () => mount(WorkflowDetail, { global: { stubs } })
// Things that must never reach the screen: keys, slug, ids, codes.
const NEVER = /release-note-x1|wf-id-1|run-id-|st_draft|st_approve|st_publish|awaiting_approval|agent_busy|step_failed|not_active/

const STEPS = [
  { key: 'st_draft', name: 'Draft the note', agent: 'ruby', playbook: 'Draft note', kind: 'ai', kind_label: 'AI',
    kind_text: 'An agent thinking with AI: results can vary.', after: [], after_names: [], approval: null,
    irreversible: false, irreversible_text: null, open_runs: 1 },
  { key: 'st_approve', name: 'Approve', agent: 'corbin', kind: 'person', kind_label: 'Person',
    kind_text: 'Waits for a person.', after: ['st_draft'], after_names: ['Draft the note'],
    approval: { text: 'The primary of corbin decides; today that is dana@example.com.', rule_text: 'The person who started a run may not approve it.' },
    irreversible: false, irreversible_text: null, open_runs: 2 },
  { key: 'st_publish', name: 'Publish', agent: 'corbin', kind: 'script', kind_label: 'Script',
    kind_text: 'A fixed script: same result every time.', after: ['st_approve'], after_names: ['Approve'],
    approval: null, irreversible: true, irreversible_text: 'Cannot be undone.', open_runs: 0 },
]
const RUN = (no, state, state_text, extra = {}) => ({
  id: `run-id-${no}`, run_no: no, label: `Run ${no}`, state, state_text, started_by_email: 'dana@example.com',
  started_by_text: null, started_at: '2026-12-01T09:00:00Z', seconds_text: '6m 10s', at_step: null, ended_at_step: null, ...extra,
})
const OVERVIEW = (may = { start: true, pause: true, resume: false }) => ({
  id: 'wf-id-1', slug: 'release-note-x1', name: 'Release note', status: 'active', status_text: 'Active',
  version_no: 3, saved_by_email: 'corbin-owner@example.com', steps: STEPS,
  summary_text: '3 steps, 2 agents, 1 approval.',
  tiles: [
    { key: 'open_runs', label: 'Open runs', value: 3, limit: 5, text: '3 of 5 allowed', detail: '2 more can start before starts queue.' },
    { key: 'waiting_on_person', label: 'Waiting on a person', value: 2, text: '2', detail: 'Oldest has waited 8m 00s.' },
    { key: 'completed', label: 'Completed, 7 days', value: 41, text: '41', detail: '3 stopped, 1 rejected.' },
    { key: 'right_first_time', label: 'Right first time', value: 0.88, text: '88%', detail: 'x' },
    { key: 'typical_time', label: 'Typical time, start to finish', value: 372, text: '6m 12s', detail: 'y' },
  ],
  schedule: { cron: '0 9 * * 1-5' }, schedule_text: 'Weekdays at 09:00 UTC, or by hand, or by an agent.',
  limits_text: 'At most 5 open runs.', may,
  recent_runs: [
    RUN(44, 'running', 'Running', { at_step: { key: 'st_approve', name: 'Approve', step_state_text: 'Waiting for a person to approve' } }),
    RUN(42, 'completed', 'Completed', { started_by_text: 'Schedule', ended_at_step: { key: 'st_publish', name: 'Publish' } }),
  ],
})

beforeEach(() => {
  setActivePinia(createPinia())
  http.get.mockReset()
  http.post.mockReset()
  route.params = { slug: 'release-note-x1' }
})

describe('header and Flow tab', () => {
  it('loading until the read ends; failed shows the server sentence', async () => {
    let fail
    setReader({ workflow: () => new Promise((_, rej) => { fail = rej }) })
    const w = mountView()
    expect(w.find('[data-testid="workflow-page-loading"]').exists()).toBe(true)
    fail(new Error('Workflow not found.'))
    await flushPromises()
    expect(w.get('[data-testid="load-failed"]').text()).toContain('Workflow not found.')
    expect(w.find('[data-testid="workflow-actions"]').exists()).toBe(false)
  })

  it('the header reads a schedule in the server\'s plain words, which never carry its cron (ent#1655)', async () => {
    setReader({ workflow: async () => ({ ...OVERVIEW(), schedule: { cron: '15 6 3 * *', enabled: true }, schedule_on: true, schedule_text: 'On day 3 of every month at 06:15 UTC, or by hand, or by an agent.' }) })
    const w = mountView()
    await flushPromises()
    expect(w.get('[data-testid="workflow-schedule"]').attributes('title')).toBe('On day 3 of every month at 06:15 UTC, or by hand, or by an agent.')
  })

  it('empty when the workflow has no steps', async () => {
    setReader({ workflow: async () => ({ ...OVERVIEW(), steps: [], recent_runs: [] }) })
    const w = mountView()
    await flushPromises()
    expect(w.get('[data-testid="workflow-page-empty"]').text()).toContain('no steps yet')
  })

  it('ready: header, five tiles, diagram with count pills, selected step in words, recent runs to the run page', async () => {
    setReader({ workflow: async () => OVERVIEW() })
    const w = mountView()
    await flushPromises()
    expect(w.get('[data-testid="workflow-title"]').text()).toBe('Release note')
    expect(w.get('[data-testid="workflow-status"]').text()).toBe('Active')
    expect(w.text()).toContain('Version 3')
    expect(w.get('[data-testid="workflow-schedule"]').attributes('title')).toContain('Weekdays at 09:00 UTC')
    expect(w.get('[data-testid="workflow-tiles"]').findAll('[data-testid="workflow-tile-value"]').map((p) => p.text()))
      .toEqual(['3 / 5', '2', '41', '88%', '6m 12s'])
    const bubbles = w.get('[data-testid="workflow-flow-canvas"]').findAll('[data-testid="workflow-step-pill"]')
    expect(bubbles.map((b) => b.attributes('title')).sort()).toEqual(['1 running', '2 waiting'])
    const sel = w.get('[data-testid="workflow-selected-step"]').text()
    expect(sel).toContain('Draft the note')
    expect(sel).toContain('Approve')
    const recent = w.get('[data-testid="workflow-recent-runs"]')
    expect(recent.text()).toContain('Run 44')
    expect(recent.text()).toContain('Schedule') // a scheduled run's starter
    expect(recent.findAllComponents(RouterLinkStub).map((l) => l.props('to')))
      .toContain('/enterprise/workflows/release-note-x1/runs/44')
    expect(w.text()).not.toMatch(NEVER)
  })

  it('Start a run and Pause show with may; none without; Resume only when may.resume', async () => {
    setReader({ workflow: async () => OVERVIEW({ start: false, pause: false, resume: false }) })
    const none = mountView()
    await flushPromises()
    expect(none.get('[data-testid="workflow-actions"]').findAll('button')).toHaveLength(0)

    setActivePinia(createPinia())
    setReader({ workflow: async () => OVERVIEW({ start: false, pause: false, resume: true }) })
    const paused = mountView()
    await flushPromises()
    expect(paused.get('[data-testid="workflow-actions"]').findAll('button').map((b) => b.text())).toEqual(['Resume'])

    setActivePinia(createPinia())
    setReader({ workflow: async () => OVERVIEW() })
    const live = mountView()
    await flushPromises()
    expect(live.get('[data-testid="workflow-actions"]').findAll('button').map((b) => b.text())).toEqual(['Pause', 'Start a run'])
  })

  it('a refused Start shows the server sentence; an accepted one posts to the module route', async () => {
    setReader({ workflow: async () => OVERVIEW() })
    http.post.mockRejectedValueOnce({ response: { status: 409, data: { detail: { code: 'start_limit', message: 'Too many starts in an hour; try again later.' } } } })
    const w = mountView()
    await flushPromises()
    const start = w.get('[data-testid="workflow-actions"]').findAll('button').find((b) => b.text() === 'Start a run')
    await start.trigger('click')
    await flushPromises()
    expect(http.post.mock.calls[0][0]).toBe('/api/enterprise/workflows/wf-id-1/runs')
    expect(w.get('[data-testid="workflow-refusal"]').text()).toBe('Too many starts in an hour; try again later.')
    expect(w.text()).not.toContain('start_limit')
  })
})

async function openTab(w, label) {
  const t = w.findAll('[role="tab"]').find((x) => x.text() === label)
  await t.trigger('click')
  await flushPromises()
}

describe('Board tab', () => {
  it('loading, then failed with the server sentence', async () => {
    let fail
    setReader({ workflow: async () => OVERVIEW(), board: () => new Promise((_, rej) => { fail = rej }) })
    const w = mountView()
    await flushPromises()
    await openTab(w, 'Board')
    expect(w.find('[data-testid="workflow-page-loading"]').exists()).toBe(true)
    fail(new Error('Workflow not found.'))
    await flushPromises()
    expect(w.get('[data-testid="load-failed"]').text()).toContain('Workflow not found.')
  })

  it('empty: every column says no runs here, and nothing has finished', async () => {
    setReader({ workflow: async () => OVERVIEW(), board: async () => ({ open: [], ended: [] }) })
    const w = mountView()
    await flushPromises()
    await openTab(w, 'Board')
    const cols = w.findAll('[data-testid="workflow-board-column"]')
    expect(cols.map((c) => c.find('h3').text())).toEqual(['Waiting to start', 'Draft the note', 'Approve', 'Publish'])
    expect(cols.every((c) => c.attributes('data-empty') === 'true')).toBe(true)
    expect(w.get('[data-testid="workflow-finished"]').text()).toContain('–')
  })

  it('ready: a card per open run in its column, why when stopped or queued, +1 more, finished below; bounded scroll', async () => {
    const at = (key, name, step_state, extra = {}) => ({ key, name, step_state, step_state_text: step_state === 'awaiting_approval' ? 'Waiting for a person to approve' : 'Running', seconds_text: '4m 01s', others: 0, ...extra })
    setReader({
      workflow: async () => OVERVIEW(),
      board: async () => ({
        open: [
          RUN(45, 'running', 'Running', { at_step: at('st_draft', 'Draft the note', 'dispatched', { others: 1, others_text: 'And 1 more step at the same time.' }) }),
          RUN(41, 'stopped', 'Stopped, waiting for a person to decide', { stop_reason: 'step_failed', stop_reason_text: 'A step failed.', at_step: at('st_draft', 'Draft the note', 'failed') }),
          RUN(43, 'running', 'Running', { at_step: at('st_approve', 'Approve', 'awaiting_approval') }),
          RUN(46, 'queued', 'Waiting to start', { queue: { text: 'Waiting to start: the workflow is at its open-run limit.', seconds: 10, queued_at: '2026-12-01T09:00:00Z' } }),
        ],
        ended: [RUN(40, 'rejected', 'Rejected at an approval')],
      }),
    })
    const w = mountView()
    await flushPromises()
    await openTab(w, 'Board')
    const cols = w.findAll('[data-testid="workflow-board-column"]')
    const labels = (c) => c.findAll('[data-testid="workflow-board-card"]').map((x) => x.findComponent(RouterLinkStub).text())
    expect(cols.map(labels)).toEqual([['Run 46'], ['Run 45', 'Run 41'], ['Run 43'], []])
    expect(cols[0].html()).toContain('at its open-run limit')
    expect(cols[1].text()).toContain('A step failed.')
    expect(cols[1].text()).toContain('+1')
    expect(cols[1].text()).toContain('4m 01s')
    expect(cols[2].html()).toContain('text-status-urgent-700') // the waiting time, in the urgent ink
    expect(w.get('[data-testid="workflow-board-counts"]').text()).toMatch(/4 open.*1 waiting on a person.*1 stopped/s)
    expect(w.get('[data-testid="workflow-finished"]').text()).toContain('Rejected at an approval')
    expect(w.get('[data-testid="workflow-board"]').classes()).toContain('overflow-x-auto')
    expect(w.text()).not.toMatch(NEVER)
  })
})

const SETUP = {
  id: 'wf-id-1', slug: 'release-note-x1', name: 'Release note', status: 'active', status_text: 'Active',
  describes_version_no: 3, read_only_text: 'Read-only. To change it, ask an agent.',
  plain_words: ['ruby runs Draft the note first.', 'After Draft the note, the primary of corbin approves or rejects at Approve.'],
  steps: STEPS, schedule_text: 'Weekdays at 09:00 UTC, or by hand, or by an agent.',
  limits_text: 'At most 5 open runs; more starts wait in a queue.',
  versions: [
    { version_no: 2, current: true, state: 'active', state_text: 'In use', saved_by_email: 'owner@example.com', saved_at: '2026-12-01T09:00:00Z',
      accepted_by_email: ['dana@example.com'], accepted_at: '2026-12-01T10:00:00Z', change_text: 'Added Approve after Draft the note.' },
    { version_no: 1, current: false, state: 'superseded', state_text: 'Replaced by a later version', saved_by_email: 'owner@example.com',
      saved_at: '2026-11-20T09:00:00Z', accepted_by_email: [], accepted_at: null, change_text: 'First version.' },
  ],
  may_do: [{ step: 'Draft the note', station_key: 'st_draft', agent: 'ruby', state: 'approved', state_text: 'Allowed', text: 'ruby may run only its Draft note skill for Draft the note.' }],
}

describe('Setup tab', () => {
  it('loading, then failed with the server sentence', async () => {
    let fail
    setReader({ workflow: async () => OVERVIEW(), setup: () => new Promise((_, rej) => { fail = rej }) })
    const w = mountView()
    await flushPromises()
    await openTab(w, 'Setup')
    expect(w.find('[data-testid="workflow-page-loading"]').exists()).toBe(true)
    fail(new Error('Workflow not found.'))
    await flushPromises()
    expect(w.get('[data-testid="load-failed"]').text()).toContain('Workflow not found.')
  })

  it('empty when there is no version and no step', async () => {
    setReader({ workflow: async () => OVERVIEW(), setup: async () => ({ ...SETUP, steps: [], versions: [], plain_words: [], may_do: [] }) })
    const w = mountView()
    await flushPromises()
    await openTab(w, 'Setup')
    expect(w.get('[data-testid="workflow-page-empty"]').text()).toContain('Nothing is set up yet')
  })

  it('ready: limits strip, the drawn steps, versions with saved and accepted, permissions line; read-only, no proposal banner', async () => {
    setReader({ workflow: async () => OVERVIEW(), setup: async () => SETUP })
    const w = mountView()
    await flushPromises()
    await openTab(w, 'Setup')
    const s = w.get('[data-testid="workflow-setup"]')
    // Redesign (mockup v2): no "In plain words" card; the steps are drawn.
    expect(s.find('[data-testid="workflow-setup-words"]').exists()).toBe(false)
    expect(s.get('[data-testid="workflow-setup-steps"]').text()).toContain('Primary of corbin')
    expect(s.get('[data-testid="workflow-setup-steps"]').text()).toContain('Cannot be undone.')
    expect(s.get('[data-testid="workflow-setup-starts"]').text()).toContain('Weekdays at 09:00 UTC')
    expect(s.get('[data-testid="workflow-setup-limit-open"]').attributes('title')).toContain('At most 5 open runs')
    const vs = s.get('[data-testid="workflow-setup-versions"]')
    const v = vs.text()
    expect(v).toMatch(/Version 2\s*Current/)
    expect(vs.html()).toContain('Accepted by dana@example.com')
    expect(vs.html()).toContain('Added Approve after Draft the note.')
    expect(v).not.toContain('Replaced by a later version') // the timeline says it (#1639 round two)
    expect(s.get('[data-testid="workflow-setup-may-do-line"]').text()).toBe('All 1 steps are allowed')
    expect(s.find('[data-testid="workflow-setup-may-do"]').exists()).toBe(false)
    await s.get('[data-testid="workflow-setup-may-do-toggle"]').trigger('click')
    expect(s.get('[data-testid="workflow-setup-may-do"]').text()).toContain('ruby may run only its Draft note skill')
    // ent#1655: the workflow is changed in the app — an Edit button, no "ask an agent".
    expect(s.html()).not.toContain('ask an agent')
    expect(s.get('[data-testid="workflow-setup-edit"]').text()).toBe('Edit')
    expect(s.findAll('button').map((b) => b.text())).not.toContain('Accept')
    expect(w.text()).not.toMatch(/proposed|Review and accept/i)
    expect(w.text()).not.toMatch(NEVER)
  })
})

describe('ent#1639 round 5: version changes as a compact list', () => {
  it('renders `changes` as list items when present, else the change sentence', async () => {
    const changes = ['Removed Count words.', 'Draft the note: renamed from Draft; now run by ruby.']
    const versions = [{ ...SETUP.versions[0], changes, change_text: changes.join(' ') }, { ...SETUP.versions[1], changes: [] }]
    setReader({ workflow: async () => OVERVIEW(), setup: async () => ({ ...SETUP, versions }) })
    const w = mountView()
    await flushPromises()
    await openTab(w, 'Setup')
    expect(w.findAll('[data-testid="workflow-setup-changes"]')).toHaveLength(0) // folded behind "N steps changed"
    const toggle = w.get('[data-testid="workflow-setup-changes-toggle"]')
    expect(toggle.text()).toBe('2 steps changed')
    await toggle.trigger('click')
    const lists = w.findAll('[data-testid="workflow-setup-changes"]')
    expect(lists).toHaveLength(1)
    expect(lists[0].findAll('li').map((l) => l.text())).toEqual(changes)
    const v = w.get('[data-testid="workflow-setup-versions"]').text()
    expect(v).toContain('First version.')
    expect(v).not.toContain(changes.join(' '))
  })
})

describe('the Board draws every open run (trinity#5252 smaller 7)', () => {
  it('a run on a step the current version no longer has, and a running run between steps, each get a card', async () => {
    setReader({
      workflow: async () => OVERVIEW(),
      board: async () => ({
        open: [
          RUN(47, 'running', 'Running', { at_step: { key: 'st_gone', name: 'Mail every customer', step_state: 'dispatched', seconds_text: '2m' } }),
          RUN(48, 'running', 'Running', { at_step: null }),
        ],
        ended: [],
      }),
    })
    const w = mountView()
    await flushPromises()
    await openTab(w, 'Board')
    expect(w.get('[data-testid="workflow-board-counts"]').text()).toContain('2 open runs')
    const cards = w.findAll('[data-testid="workflow-board-card"]')
    expect(cards.map((c) => c.findComponent(RouterLinkStub).text()).sort()).toEqual(['Run 47', 'Run 48'])
    const other = w.findAll('[data-testid="workflow-board-column"]').find((c) => c.attributes('data-other') === 'true')
    expect(other.find('h3').text()).toBe('Elsewhere')
    expect(other.text()).toContain('Mail every customer')
    expect(other.text()).toContain('Between steps')
    expect(other.get('header [data-testid="workflow-kind-icon"]').attributes('data-kind')).toBe('unknown')
  })

  it('with every open run on a shown step, there is no "Elsewhere" column', async () => {
    setReader({ workflow: async () => OVERVIEW(), board: async () => ({ open: [], ended: [] }) })
    const w = mountView()
    await flushPromises()
    await openTab(w, 'Board')
    expect(w.findAll('[data-testid="workflow-board-column"]').some((c) => c.attributes('data-other') === 'true')).toBe(false)
  })
})
