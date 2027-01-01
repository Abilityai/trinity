// @vitest-environment jsdom
/**
 * trinity-enterprise#1655 — who can start a run, mounted: the form's "Who can
 * start a run" section (people always, named agents picked from the catalog by
 * their labels) and the `starters` it sends; the server's refusal for a named
 * agent beside that section; Setup saying who can start and a switched-off
 * schedule; the header and Setup taking the server's schedule sentence as it
 * is; a run started by an agent read as "Started by <label>" on the run page
 * and in the runs lists. No key, id, slug or code is drawn.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises, RouterLinkStub } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { reactive } from 'vue'

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn() }))
vi.mock('axios', () => {
  const inst = {
    get: (...a) => http.get(...a), post: (...a) => http.post(...a), put: (...a) => http.put(...a),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } }, defaults: { headers: { common: {} } },
  }
  return { default: { ...inst, create: () => inst } }
})
globalThis.ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} }
const route = reactive({ params: {} })
const push = vi.fn()
vi.mock('vue-router', async (orig) => ({ ...(await orig()), useRoute: () => route, useRouter: () => ({ push }) }))

import WorkflowForm from '../../src/views/enterprise/workflows/WorkflowForm.vue'
import WorkflowSetupTab from '../../src/views/enterprise/workflows/WorkflowSetupTab.vue'
import WorkflowDetail from '../../src/views/enterprise/workflows/WorkflowDetail.vue'
import WorkflowRun from '../../src/views/enterprise/workflows/WorkflowRun.vue'
import WorkflowBoardTab from '../../src/views/enterprise/workflows/WorkflowBoardTab.vue'
import { setReader, useWorkflowsStore } from '../../src/stores/workflows'

const stubs = { NavBar: true, 'router-link': RouterLinkStub, RouterLink: RouterLinkStub }
const LIMITS = {
  defaults: { open_runs: 3, waiting_approvals: 2, starts: { count: 10, per: 'hour' } },
  ceilings: { open_runs: 50, waiting_approvals: 50, starts: { hour: 120, day: 1000 } },
}
const pb = (name) => ({ name, description: `Does ${name}.`, script: false, parameters: [], results: [], gated: false, selectable: true, message: null })
const CATALOG = {
  agents: [
    { name: 'piper', label: 'Piper the planner', is_owner: true, running: true, agreement: 'yours', playbooks: [pb('fact-sheet')] },
    { name: 'ruby', label: 'Ruby', is_owner: true, running: true, agreement: 'yours', playbooks: [pb('draft-note')] },
  ],
  limits: LIMITS,
  examples: [],
}
const OK = () => ({ ok: true, refusals: [], agents: [], message: 'Ready to save.' })
const DEF = (extra = {}) => ({ slug: 'brief', name: 'Brief', stop_owner: null,
  stations: [{ key: 'draft', agent: 'ruby', playbook: 'draft-note', after: [], when: null, inputs: {}, outputs: {} }], ...extra })

let check
beforeEach(() => {
  setActivePinia(createPinia())
  route.params = {}
  push.mockReset()
  http.get.mockReset(); http.post.mockReset(); http.put.mockReset()
  check = vi.fn(async () => OK())
  setReader({ catalog: async () => CATALOG, check })
  vi.useFakeTimers()
})
afterEach(() => { vi.useRealTimers(); setReader(null) })

async function settle() {
  await flushPromises()
  await vi.advanceTimersByTimeAsync(600)
  await flushPromises()
}
const editWith = (def, extra = {}) => {
  route.params = { slug: 'brief' }
  setReader({
    catalog: async () => CATALOG, check,
    form: async () => ({ workflow: { id: 'wf_5', slug: 'brief', name: 'Brief' }, definition: def,
      limits: { open_runs: 3, waiting_approvals: 2, starts: { count: 10, per: 'hour' } }, limit_numbers: LIMITS, editable: true,
      schedule_text: 'Starts by hand; no schedule.', schedule_on: null, starters: [], ...extra }),
  })
  http.put.mockResolvedValue({ data: {} })
}
const NEVER_FORM = /\bpiper\b|wf_5|starter_agent_unreachable|starters_invalid/

describe('the form: who can start a run', () => {
  // ent#1549 review 8: the module lets the owner, the stop owner and an admin start a run (service._may_start),
  // not everyone who can open the workflow (a person who can only read it is refused `not_workflow_starter`).
  it('names the people who may start a run (owner, stop owner, admins); the agents are picked by their labels and go out as `starters`', async () => {
    http.post.mockResolvedValue({ data: { workflow: { id: 'wf_1', slug: 'brief' } } })
    const w = mount(WorkflowForm, { global: { stubs }, attachTo: document.body })
    await flushPromises()
    const sec = w.get('[data-testid="wf-form-starters"]')
    expect(sec.text()).toContain('Who can start a run')
    expect(sec.get('[data-testid="wf-form-starters-people"]').text()).toBe("The workflow's owner, its stop owner and admins")
    expect(sec.text()).not.toContain('People who can open this workflow')
    expect(sec.text()).toContain('These agents too')
    const options = sec.findAll('[data-testid="wf-form-starter-option"]')
    expect(options.map((o) => o.text())).toEqual(['Piper the planner', 'Ruby'])
    expect(sec.text()).not.toMatch(NEVER_FORM)
    // A workflow nobody names an agent on sends no `starters`.
    await w.get('[data-testid="wf-form-name"]').setValue('Brief')
    const input = w.get('[data-testid="wf-form-add-step"]')
    await input.trigger('focus')
    await input.setValue('/draft')
    await input.trigger('keydown', { key: 'Enter' })
    await settle()
    expect('starters' in check.mock.calls.at(-1)[0]).toBe(false)
    // Picking two (in any order) sends them sorted.
    await options[1].get('input').setValue(true)
    await options[0].get('input').setValue(true)
    await settle()
    expect(check.mock.calls.at(-1)[0].starters).toEqual(['piper', 'ruby'])
    await w.get('[data-testid="wf-form-save"]').trigger('click')
    await flushPromises()
    expect(http.post.mock.calls.at(-1)[1].starters).toEqual(['piper', 'ruby'])
    w.unmount()
  })

  it('"By hand" says a person starts each run when no agent is named, and names the ticked agents by their labels', async () => {
    const w = mount(WorkflowForm, { global: { stubs }, attachTo: document.body })
    await flushPromises()
    const sentence = () => w.get('[data-testid="wf-form-schedule-sentence"]').text()
    expect(sentence()).toBe('A person starts each run.')
    const options = w.findAll('[data-testid="wf-form-starter-option"]')
    await options[1].get('input').setValue(true)
    expect(sentence()).toBe('A person or Ruby starts each run.')
    await options[0].get('input').setValue(true)
    expect(sentence()).toBe('A person, Piper the planner or Ruby starts each run.')
    expect(sentence()).not.toMatch(/\bpiper\b|\bruby\b/)
    await options[0].get('input').setValue(false)
    await options[1].get('input').setValue(false)
    expect(sentence()).toBe('A person starts each run.')
    w.unmount()
  })

  it('an edit shows the saved agents ticked, sends an unchanged list back as read, and none when all are taken off', async () => {
    const saved = ['ruby']
    editWith(DEF({ starters: saved }), { starters: [{ agent: 'ruby', label: 'Ruby' }] })
    const w = mount(WorkflowForm, { global: { stubs } })
    await flushPromises()
    const ruby = w.findAll('[data-testid="wf-form-starter-option"]').find((o) => o.text() === 'Ruby')
    expect(ruby.get('input').element.checked).toBe(true)
    await w.get('[data-testid="wf-form-name"]').setValue('Brief two')
    await settle()
    await w.get('[data-testid="wf-form-save"]').trigger('click')
    await flushPromises()
    expect(http.put.mock.calls.at(-1)[1].starters).toEqual(saved)
    await ruby.get('input').setValue(false)
    await settle()
    expect('starters' in check.mock.calls.at(-1)[0]).toBe(false)
  })

  it('a saved agent the person cannot pick any more is still shown by its label and stays ticked', async () => {
    editWith(DEF({ starters: ['nova'] }), { starters: [{ agent: 'nova', label: 'Nova reporter' }] })
    const w = mount(WorkflowForm, { global: { stubs } })
    await flushPromises()
    const nova = w.findAll('[data-testid="wf-form-starter-option"]').find((o) => o.text() === 'Nova reporter')
    expect(nova.get('input').element.checked).toBe(true)
  })

  it("the server's refusal for a named agent shows as its sentence in that section, never its code", async () => {
    editWith(DEF({ starters: ['ruby'] }), { starters: [{ agent: 'ruby', label: 'Ruby' }] })
    check.mockResolvedValue({ ok: false, message: 'x', agents: [], refusals: [
      { code: 'starter_agent_unreachable', step: null, agent: 'ruby', message: 'You cannot open the agent ruby, so it cannot start this workflow.' },
    ] })
    const w = mount(WorkflowForm, { global: { stubs } })
    await flushPromises()
    await w.get('[data-testid="wf-form-name"]').setValue('Brief two')
    await settle()
    expect(w.get('[data-testid="wf-form-starters-refusal"]').text()).toBe('You cannot open the agent ruby, so it cannot start this workflow.')
    expect(w.find('[data-testid="wf-form-refusal"]').exists()).toBe(false)
    expect(w.get('[data-testid="wf-form-save"]').attributes('disabled')).toBeDefined()
  })

  it("the platform's own agent is never offered as a starter (the catalog marks it may_start: false)", async () => {
    setReader({ catalog: async () => ({ ...CATALOG, agents: [...CATALOG.agents,
      { name: 'trinity-system', label: 'trinity-system', is_owner: false, may_start: false, running: true, agreement: 'yours', playbooks: [pb('health')] }] }), check })
    const w = mount(WorkflowForm, { global: { stubs } })
    await flushPromises()
    const options = w.findAll('[data-testid="wf-form-starter-option"]')
    expect(options.map((o) => o.text())).toEqual(['Piper the planner', 'Ruby'])
    w.unmount()
  })

  it("the server's refusal of the platform's own agent shows in that section as its sentence", async () => {
    editWith(DEF({ starters: ['ruby'] }), { starters: [{ agent: 'ruby', label: 'Ruby' }] })
    const SENT = "The platform's own agent, trinity-system, can't be named to start this workflow."
    check.mockResolvedValue({ ok: false, message: 'x', agents: [], refusals: [
      { code: 'starter_is_system_agent', step: null, agent: 'trinity-system', message: SENT },
    ] })
    const w = mount(WorkflowForm, { global: { stubs } })
    await flushPromises()
    await w.get('[data-testid="wf-form-name"]').setValue('Brief two')
    await settle()
    expect(w.get('[data-testid="wf-form-starters-refusal"]').text()).toBe(SENT)
    expect(w.find('[data-testid="wf-form-refusal"]').exists()).toBe(false)
  })

  it("a saved custom schedule's words come from the form read itself", async () => {
    vi.setSystemTime(new Date('2026-12-14T10:00:00Z'))
    editWith(DEF({ schedule: { cron: '*/15 8-18 * * 1-5', enabled: true } }),
      { schedule_text: 'A custom schedule; next run Monday 14 December at 10:15 UTC, or by hand.', schedule_on: true })
    const w = mount(WorkflowForm, { global: { stubs } })
    await flushPromises()
    expect(w.get('[data-testid="wf-form-schedule-sentence"]').text()).toBe('A custom schedule; next run Monday 14 December at 10:15 UTC, or by hand.')
  })
})

describe('the form: a custom schedule follows its switch (ent#1655 F1)', () => {
  const CUSTOM = '*/15 8-18 * * 1-5'
  const OFF_TEXT = 'A custom schedule, switched off; starts by hand.'
  const ON_TEXT = 'A custom schedule; next run Monday 14 December at 10:15 UTC, or by hand.'
  const sentence = (w) => w.get('[data-testid="wf-form-schedule-sentence"]').text()
  const times = (text, re) => (text.match(re) || []).length
  const open = async (enabled, text) => {
    vi.setSystemTime(new Date('2026-12-14T10:00:00Z'))
    editWith(DEF({ schedule: { cron: CUSTOM, enabled } }), { schedule_text: text, schedule_on: enabled })
    const w = mount(WorkflowForm, { global: { stubs } })
    await flushPromises()
    return w
  }

  it('saved off and untouched: the off sentence, said once', async () => {
    const w = await open(false, OFF_TEXT)
    expect(sentence(w)).toBe(OFF_TEXT)
    expect(times(sentence(w), /off/g)).toBe(1)
  })

  it('saved off, then switched on: it reads as on', async () => {
    const w = await open(false, OFF_TEXT)
    await w.get('[data-testid="wf-form-schedule-on"]').trigger('click')
    expect(sentence(w)).not.toMatch(/off/)
    expect(sentence(w)).toMatch(/^A custom schedule/)
  })

  it('saved on, then switched off: off once, and no next run; back on reads the saved sentence', async () => {
    const w = await open(true, ON_TEXT)
    expect(sentence(w)).toBe(ON_TEXT)
    await w.get('[data-testid="wf-form-schedule-on"]').trigger('click')
    expect(times(sentence(w), /off/g)).toBe(1)
    expect(sentence(w)).not.toMatch(/next run/)
    await w.get('[data-testid="wf-form-schedule-on"]').trigger('click')
    expect(sentence(w)).toBe(ON_TEXT)
  })
})

describe('Setup and the header', () => {
  const SETUP = (extra = {}) => ({
    describes_version_no: 2, read_only_text: '', versions: [], may_do: [],
    steps: [{ key: 'a', name: 'Draft the note', kind: 'ai', agent: 'ruby', skill: 'draft-note' }],
    schedule: null, schedule_on: null, schedule_text: 'Starts by hand or by an agent; no schedule.',
    starters: [{ agent: 'ruby', label: 'Ruby' }, { agent: 'piper', label: 'Piper the planner' }],
    starters_text: 'People who can open this workflow can start a run. These agents can too: Piper the planner and Ruby.',
    limits: { open_runs: 3, waiting_approvals: 2, starts: { count: 10, per: 'hour' } }, ...extra,
  })
  const mountSetup = (data) => {
    const store = useWorkflowsStore()
    store.setup = { hasLoaded: true, loading: false, error: null, data }
    return mount(WorkflowSetupTab, { props: { slug: 'brief' }, global: { stubs } })
  }

  it('Setup says who can start a run, the agents by their labels', async () => {
    const w = mountSetup(SETUP())
    await flushPromises()
    const who = w.get('[data-testid="workflow-setup-starters"]')
    expect(who.text()).toContain('People who can open this workflow can start a run. These agents can too: Piper the planner and Ruby.')
    expect(who.text()).not.toMatch(/\bpiper\b/)
  })

  it('a switched-off schedule reads "On a schedule, switched off"', async () => {
    const text = 'On a schedule, switched off; starts by hand.'
    const w = mountSetup(SETUP({ schedule: { cron: '0 9 * * 1-5', enabled: false }, schedule_on: false, schedule_text: text, starters: [], starters_text: 'People who can open this workflow can start a run.' }))
    await flushPromises()
    expect(w.get('[data-testid="workflow-setup-limit-starts"]').text()).toContain('On a schedule, switched off')
    expect(w.get('[data-testid="workflow-setup-starts"]').text()).toBe(text)
    expect(w.html()).not.toContain('0 9 * * 1-5')
  })

  it("an on schedule reads On a schedule with the server's sentence as is", async () => {
    const text = 'Every hour at 15 minutes past, or by hand.'
    const w = mountSetup(SETUP({ schedule: { cron: '15 * * * *', enabled: true }, schedule_on: true, schedule_text: text }))
    await flushPromises()
    expect(w.get('[data-testid="workflow-setup-limit-starts"]').text()).toContain('On a schedule')
    expect(w.get('[data-testid="workflow-setup-limit-starts"]').text()).not.toContain('switched off')
    expect(w.get('[data-testid="workflow-setup-limit-starts"]').attributes('title')).toBe(text)
  })

  it('an archived workflow: Setup says its schedule is stopped, not "On a schedule" (ent#1655 F2)', async () => {
    const text = 'The schedule is stopped while this workflow is archived.'
    const w = mountSetup(SETUP({ archived: true, schedule: { cron: '0 9 * * 1-5', enabled: true }, schedule_on: false, schedule_text: text }))
    await flushPromises()
    const tile = w.get('[data-testid="workflow-setup-limit-starts"]')
    expect(tile.text()).toContain('Stopped while archived')
    expect(tile.text()).not.toContain('On a schedule')
    expect(tile.attributes('title')).toBe(text)
  })

  it("the header takes the server's schedule sentence as it is", async () => {
    route.params = { slug: 'brief' }
    const text = 'On day 3 of every month at 06:15 UTC, or by hand, or by an agent.'
    setReader({ workflow: async () => ({ id: 'wf-id-1', slug: 'brief', name: 'Brief', status: 'active', status_text: 'Active', version_no: 2,
      steps: [{ key: 'a', name: 'Draft', agent: 'ruby', kind: 'ai', after: [] }], tiles: [], recent_runs: [],
      schedule: { cron: '15 6 3 * *', enabled: true }, schedule_on: true, schedule_text: text, may: {} }) })
    const w = mount(WorkflowDetail, { global: { stubs } })
    await flushPromises()
    expect(w.get('[data-testid="workflow-schedule"]').attributes('title')).toBe(text)
  })
})

describe('a run an agent started', () => {
  const AGENT_RUN = { id: 'run-id-7', run_no: 7, label: 'Run 7', state: 'completed', state_text: 'Completed',
    trigger_kind: 'agent', started_by_email: 'owner@example.com', started_by_agent: 'nova', started_by_agent_label: 'Nova reporter',
    started_by_text: 'Started by Nova reporter', started_at: '2026-12-01T09:00:00Z', seconds_text: '1m', at_step: null, ended_at_step: null }

  it('the recent runs say "Started by <label>", not the owner and not the name', async () => {
    route.params = { slug: 'brief' }
    setReader({ workflow: async () => ({ id: 'wf-id-1', slug: 'brief', name: 'Brief', status: 'active', status_text: 'Active', version_no: 2,
      steps: [{ key: 'a', name: 'Draft', agent: 'ruby', kind: 'ai', after: [] }], tiles: [], recent_runs: [AGENT_RUN],
      schedule: null, schedule_text: 'Starts by hand or by an agent; no schedule.', may: {} }) })
    const w = mount(WorkflowDetail, { global: { stubs } })
    await flushPromises()
    const recent = w.get('[data-testid="workflow-recent-runs"]')
    expect(recent.get('[data-testid="workflow-run-started-by-agent"]').text()).toBe('Started by Nova reporter')
    expect(recent.find('[data-testid="workflow-person"]').exists()).toBe(false)
    expect(recent.text()).not.toContain('owner')
    expect(recent.text()).not.toMatch(/\bnova\b/)
  })

  it('the board says "Started by <label>" on an open card and in Finished, not the owner and not the name', async () => {
    const store = useWorkflowsStore()
    const open = [{ ...AGENT_RUN, run_no: 8, label: 'Run 8', state: 'running', state_text: 'Running',
      at_step: { key: 'a', name: 'Draft', seconds_text: '2m', step_state: 'dispatched' } }]
    const PERSON_RUN = { ...AGENT_RUN, run_no: 6, label: 'Run 6', trigger_kind: 'manual', started_by_agent: null,
      started_by_agent_label: null, started_by_text: null, started_by_email: 'dana@example.com' }
    store.board = { data: { open, ended: [AGENT_RUN, PERSON_RUN], queue_text: '' }, hasLoaded: true, loading: false, error: null }
    store.boardSlug = 'brief'
    const w = mount(WorkflowBoardTab, { props: { wf: { steps: [{ key: 'a', name: 'Draft', agent: 'ruby', kind: 'ai', after: [] }] }, slug: 'brief' },
      global: { stubs } })
    await flushPromises()
    const card = w.get('[data-testid="workflow-board-card"]')
    expect(card.get('[data-testid="workflow-run-started-by-agent"]').text()).toBe('Started by Nova reporter')
    const finished = w.get('[data-testid="workflow-finished"]')
    const rows = finished.findAll('tr')
    expect(rows[0].get('[data-testid="workflow-run-started-by-agent"]').text()).toBe('Started by Nova reporter')
    expect(rows[1].find('[data-testid="workflow-run-started-by-agent"]').exists()).toBe(false)   // a person's run shows the person
    expect(rows[1].text()).toContain('dana')
    for (const part of [card, rows[0]]) {
      expect(part.text()).not.toContain('owner')
      expect(part.text()).not.toMatch(/\bnova\b/)
    }
  })

  it('the run page says "Started by <label>" in its meta row and header sentence', async () => {
    route.params = { slug: 'brief', runNo: '7' }
    setReader({
      run: async () => ({ id: 'run-id-7', run_no: 7, label: 'Run 7', state: 'completed', state_text: 'Completed', title: 'Run 7', workflowName: 'Brief',
        steps: [], pageSteps: [], states: {}, may: {}, may_text: {}, stop_line: null, waits_for: null,
        header: { trigger_kind: 'agent', started_by_email: 'owner@example.com', started_by_agent: 'nova', started_by_agent_label: 'Nova reporter',
          started_by_text: 'Started by Nova reporter.', started_at: '2026-12-01T09:00:00Z', started_at_text: 'Today 09:00', seconds_text: '1m' } }),
      events: async () => ({ events: [], total: 0 }),
    })
    const w = mount(WorkflowRun, { global: { stubs } })
    await flushPromises()
    expect(w.text()).toContain('Started by Nova reporter')
    // ent#1655 F2: "Started" is said once in the header, not "Started by Nova reporter" beside "Started Today 09:00"
    const head = w.get('[data-testid="workflow-run-header"]').text()
    expect((head.match(/Started/g) || []).length).toBe(1)
    expect(head).toContain('Today 09:00')
    expect(w.text()).not.toContain('owner@example.com')
    expect(w.text()).not.toMatch(/\bnova\b/)
  })
})
