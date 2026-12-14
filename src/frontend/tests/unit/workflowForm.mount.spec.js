// @vitest-environment jsdom
/**
 * trinity-enterprise#1655 — the create-and-change workflow form, mounted:
 * add a step by typing and by keyboard, a refusal beside its step, the
 * read-only sentence, limits on edit (the limits act first, each outcome on
 * its own card), an example with an unresolved step, Create disabled until
 * the check read passes, and the exact definition sent on create and on edit.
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
const route = reactive({ params: {} })
const push = vi.fn()
vi.mock('vue-router', async (orig) => ({ ...(await orig()), useRoute: () => route, useRouter: () => ({ push }) }))

import WorkflowForm from '../../src/views/enterprise/workflows/WorkflowForm.vue'
import { setReader } from '../../src/stores/workflows'

const stubs = { NavBar: true, 'router-link': RouterLinkStub, RouterLink: RouterLinkStub }
const B = '/api/enterprise/workflows'
const GATE = "Needs a person's approval each time; a workflow cannot run it yet."
const LIMITS = {
  defaults: { open_runs: 3, waiting_approvals: 2, starts: { count: 10, per: 'hour' } },
  ceilings: { open_runs: 50, waiting_approvals: 50, starts: { hour: 120, day: 1000 } },
}
const pb = (name, extra = {}) => ({ name, description: `Does ${name}.`, script: false, argument_hint: null, parameters: [], results: [], gated: false, selectable: true, message: null, ...extra })
const CATALOG = {
  agents: [
    { name: 'piper', is_owner: true, running: true, agreement: 'yours', decider: null, agreement_message: 'Your agent: accepted when you save.',
      playbooks: [pb('fact-sheet'), pb('facts-count', { script: true }), pb('fact-publish', { gated: true, selectable: false, message: GATE })] },
    { name: 'ruby', is_owner: true, running: true, agreement: 'yours', decider: null, agreement_message: 'Your agent: accepted when you save.',
      playbooks: [pb('draft-note', { results: [{ name: 'the_note', type: 'string' }] })] },
    { name: 'sage', is_owner: false, running: true, agreement: 'asked', decider: 'dana', agreement_message: 'dana is asked to agree.',
      playbooks: [pb('fact-check', { parameters: [{ name: 'text' }, { name: 'source' }] })] },
  ],
  limits: LIMITS,
  examples: [
    { id: 'weekly-numbers', name: 'Weekly numbers report', description: 'Collect, summarise, send.', ready: false,
      steps: [
        { key: 'collect', name: 'Collect the numbers', playbook: 'collect-numbers', resolved: 'unresolved', agent: null, candidates: [], message: 'No agent you can open has /collect-numbers. Pick a playbook.' },
        { key: 'summarise', name: 'Summarise', playbook: 'draft-note', resolved: 'prefilled', agent: 'ruby', candidates: ['ruby'], message: null },
      ] },
    { id: 'release-note', name: 'Release note', description: 'Draft, check, approve, publish.', ready: true, steps: [] },
  ],
}
const OK = (agents = []) => ({ ok: true, refusals: [], agents, message: 'Ready to save.' })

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
async function mountNew() {
  const w = mount(WorkflowForm, { global: { stubs }, attachTo: document.body })
  await flushPromises()
  return w
}
async function type(w, text) {
  const input = w.get('[data-testid="wf-form-add-step"]')
  await input.trigger('focus')
  await input.setValue(text)
}
const titles = (w) => w.findAll('[data-testid="wf-form-step-title"], [data-testid="wf-form-step-name"]').map((x) => x.element.value ?? x.text())

describe('adding a step', () => {
  it('by typing: `/fact` lists the matching playbooks, the typed part marked, a gated one disabled with its sentence; Enter adds', async () => {
    const w = await mountNew()
    await type(w, '/fact')
    const opts = w.findAll('[data-testid="wf-form-picker-option"]')
    expect(opts.map((o) => o.find('mark').text())).toEqual(['fact', 'fact', 'fact', 'fact'])
    const gated = opts.find((o) => o.text().includes('fact-publish'))
    expect(gated.attributes('aria-disabled')).toBe('true')
    expect(gated.text()).toContain(GATE)
    expect(w.find('[data-testid="wf-form-picker-approval"]').exists()).toBe(true)
    await w.get('[data-testid="wf-form-add-step"]').trigger('keydown', { key: 'Enter' })
    expect(w.findAll('[data-testid="wf-form-step"]')).toHaveLength(1)
    expect(w.get('[data-testid="wf-form-step-name"]').element.value).toBe('Fact sheet')
    expect(w.text()).not.toMatch(/fact-sheet-|wf_|\{/)
  })

  it('by keyboard: ↓ skips the disabled row, Enter adds; "approve" offers A person approves; the handle moves a step with ↑', async () => {
    const w = await mountNew()
    await type(w, '/fact')
    const input = w.get('[data-testid="wf-form-add-step"]')
    await input.trigger('keydown', { key: 'ArrowDown' }) // fact-sheet → facts-count
    await input.trigger('keydown', { key: 'ArrowDown' }) // skips gated fact-publish → fact-check
    await input.trigger('keydown', { key: 'Enter' })
    expect(w.findAll('[data-testid="wf-form-step"]')).toHaveLength(1)
    await type(w, 'approve')
    expect(w.findAll('[data-testid="wf-form-picker-option"]')).toHaveLength(0)
    await w.get('[data-testid="wf-form-add-step"]').trigger('keydown', { key: 'Enter' })
    const rows = w.findAll('[data-testid="wf-form-step"]')
    expect(rows).toHaveLength(2)
    expect(rows[1].get('[data-testid="workflow-kind-icon"]').attributes('data-kind')).toBe('person')
    expect(rows[0].text()).toContain('sage')
    await rows[1].get('[data-testid="wf-form-step-handle"]').trigger('keydown', { key: 'ArrowUp' })
    const after = w.findAll('[data-testid="wf-form-step"]')
    expect(after[0].get('[data-testid="workflow-kind-icon"]').attributes('data-kind')).toBe('person')
    // The step just added is open in place: its "Remove step" removes it.
    expect(after[0].get('[data-testid="wf-form-step-toggle"]').attributes('aria-expanded')).toBe('true')
    await after[0].get('[data-testid="wf-form-step-remove"]').trigger('click')
    expect(w.findAll('[data-testid="wf-form-step"]')).toHaveLength(1)
  })
})

describe('check and save', () => {
  it('Create is disabled until the check read says ok, then sends the exact definition and opens the workflow', async () => {
    http.post.mockResolvedValue({ data: { workflow: { id: 'wf_1', slug: 'release-note' } } })
    const w = await mountNew()
    const save = () => w.get('[data-testid="wf-form-save"]')
    expect(save().attributes('disabled')).toBeDefined()
    await w.get('[data-testid="wf-form-name"]').setValue('Release note')
    await type(w, '/draft')
    await w.get('[data-testid="wf-form-add-step"]').trigger('keydown', { key: 'Enter' })
    await w.get('[data-testid="wf-form-step-instructions"]').setValue('Plain words, under 200 words.')
    await type(w, '/fact-check')
    await w.get('[data-testid="wf-form-add-step"]').trigger('keydown', { key: 'Enter' })
    // Step 2's "Text to check" takes step 1's result; "Source" is typed.
    await w.get('[data-testid="wf-form-use-result"]').trigger('click')
    const texts = w.findAll('[data-testid="wf-form-value-text"]')
    await texts[texts.length - 1].setValue('CHANGELOG.md')
    expect(w.get('[data-testid="wf-form-value-chip"]').text()).toBe('Draft note · the note')
    expect(save().attributes('disabled')).toBeDefined() // not checked yet
    check.mockResolvedValueOnce({ ok: false, refusals: [{ code: 'agent_not_running', message: 'x', step: 'fact-check', agent: 'sage' }], agents: [] })
    await settle()
    expect(save().attributes('disabled')).toBeDefined()
    await w.get('[data-testid="wf-form-limit-open"]').setValue('4')
    check.mockResolvedValue(OK([
      { agent: 'ruby', steps: ['draft-note'], agreement: 'yours', decider: null, message: '' },
      { agent: 'sage', steps: ['fact-check'], agreement: 'asked', decider: 'dana', message: 'dana is asked to agree for sage.' },
    ]))
    await settle()
    expect(save().attributes('disabled')).toBeUndefined()
    expect(w.get('[data-testid="wf-form-agree-footer"]').text()).toBe('Runs can start once dana agrees to step 2.')
    await save().trigger('click')
    await flushPromises()
    expect(http.post).toHaveBeenCalledTimes(1)
    expect(http.post.mock.calls[0][0]).toBe(B)
    expect(http.post.mock.calls[0][1]).toEqual({
      slug: 'release-note',
      name: 'Release note',
      limits: { open_runs: 4, waiting_approvals: 2, starts: { count: 10, per: 'hour' } },
      stations: [
        { key: 'draft-note', name: 'Draft note', after: [], agent: 'ruby', playbook: 'draft-note',
          instructions: 'Plain words, under 200 words.', outputs: { the_note: 'string' } },
        { key: 'fact-check', name: 'Fact check', after: ['draft-note'], agent: 'sage', playbook: 'fact-check',
          with: { text: { from: { step: 'draft-note', field: 'the_note' } }, source: { value: 'CHANGELOG.md' } } },
      ],
    })
    expect(push).toHaveBeenCalledWith('/enterprise/workflows/release-note')
  })

  it("a refusal is shown beside its step in plain words; one the form has no words for at the top in the server's sentence", async () => {
    const w = await mountNew()
    await w.get('[data-testid="wf-form-name"]').setValue('Facts')
    await type(w, '/fact-sheet')
    await w.get('[data-testid="wf-form-add-step"]').trigger('keydown', { key: 'Enter' })
    await type(w, '/fact-check')
    await w.get('[data-testid="wf-form-add-step"]').trigger('keydown', { key: 'Enter' })
    check.mockResolvedValue({ ok: false, message: '2 things to fix before this can be saved.', agents: [], refusals: [
      { code: 'playbook_not_found', message: 'Station fact-check: sage has no playbook fact-check.', step: 'fact-check', agent: 'sage', playbook: 'fact-check' },
      { code: 'schedule_invalid', message: 'The schedule is not valid.', step: null, agent: null },
    ] })
    await settle()
    const rows = w.findAll('[data-testid="wf-form-step"]')
    expect(rows[0].find('[data-testid="wf-form-step-refusal"]').exists()).toBe(false)
    expect(rows[1].get('[data-testid="wf-form-step-refusal"]').text()).toBe('sage no longer has this playbook. Pick another.')
    expect(w.get('[data-testid="wf-form-refusal"]').text()).toBe('The schedule is not valid.')
    expect(w.get('[data-testid="wf-form-save"]').attributes('disabled')).toBeDefined()
  })
})

describe('an approval step (ent#1655)', () => {
  it('a create with a draft, "A person approves" and a cannot-be-undone step sends the approval as kind + approver only', async () => {
    http.post.mockResolvedValue({ data: { workflow: { id: 'wf_2', slug: 'checked-release' } } })
    const w = await mountNew()
    await w.get('[data-testid="wf-form-name"]').setValue('Checked release')
    await type(w, '/draft')
    await w.get('[data-testid="wf-form-add-step"]').trigger('keydown', { key: 'Enter' })
    await type(w, 'approve')
    await w.get('[data-testid="wf-form-add-step"]').trigger('keydown', { key: 'Enter' })
    await type(w, '/fact-check')
    await w.get('[data-testid="wf-form-add-step"]').trigger('keydown', { key: 'Enter' })
    await w.get('[data-testid="wf-form-step-irreversible-toggle"]').trigger('click')
    await settle()
    await w.get('[data-testid="wf-form-save"]').trigger('click')
    await flushPromises()
    const stations = [
      { key: 'draft-note', name: 'Draft note', after: [], agent: 'ruby', playbook: 'draft-note' },
      { key: 'approve', name: 'Approve', after: ['draft-note'], kind: 'approval', approver: { role: 'approver', agent: 'sage' } },
      { key: 'fact-check', name: 'Fact check', after: ['approve'], agent: 'sage', playbook: 'fact-check', irreversible: true },
    ]
    expect(check.mock.calls.at(-1)[0].stations).toEqual(stations)
    expect(http.post.mock.calls[0][1]).toEqual({
      slug: 'checked-release', name: 'Checked release',
      limits: { open_runs: 3, waiting_approvals: 2, starts: { count: 10, per: 'hour' } },
      stations,
    })
  })

  it('an edit of a saved approval step sends it back without the top-level agent the read carries', async () => {
    route.params = { slug: 'gate' }
    const DEF = { slug: 'gate', name: 'Gate', stations: [
      { key: 'draft', agent: 'ruby', playbook: 'draft-note', after: [], when: null, inputs: {}, outputs: {} },
      { key: 'ok', kind: 'approval', agent: 'ruby', approver: { role: 'primary', agent: 'ruby' }, after: ['draft'], when: null },
    ] }
    setReader({ catalog: async () => CATALOG, check, form: async () => ({
      workflow: { id: 'wf_9', slug: 'gate', name: 'Gate' }, definition: DEF,
      limits: { open_runs: 4, waiting_approvals: 2, starts: { count: 10, per: 'hour' } }, limit_numbers: LIMITS, editable: true }) })
    http.put.mockResolvedValue({ data: {} })
    const w = mount(WorkflowForm, { global: { stubs } })
    await flushPromises()
    await w.get('[data-testid="wf-form-name"]').setValue('Gate two')
    await settle()
    await w.get('[data-testid="wf-form-save"]').trigger('click')
    await flushPromises()
    expect(http.put.mock.calls.at(-1)[1].stations[1]).toEqual(
      { key: 'ok', kind: 'approval', approver: { role: 'primary', agent: 'ruby' }, after: ['draft'], when: null })
  })
})

describe('where a refusal is shown (ent#1655)', () => {
  it('a refusal naming a step is beside that step even with no mapped words, without the "Station <key>:" prefix; the page never shows a step key', async () => {
    const w = await mountNew()
    await w.get('[data-testid="wf-form-name"]').setValue('Facts')
    await type(w, '/fact-sheet')
    await w.get('[data-testid="wf-form-add-step"]').trigger('keydown', { key: 'Enter' })
    await type(w, '/fact-check')
    await w.get('[data-testid="wf-form-add-step"]').trigger('keydown', { key: 'Enter' })
    check.mockResolvedValue({ ok: false, message: 'x', agents: [], refusals: [
      { code: 'text_fence', message: 'Station fact-check: instructions may not hold three backticks or tildes in a row.', step: 'fact-check' },
    ] })
    await settle()
    const rows = w.findAll('[data-testid="wf-form-step"]')
    expect(rows[1].get('[data-testid="wf-form-step-refusal"]').text()).toBe('Instructions may not hold three backticks or tildes in a row.')
    expect(w.find('[data-testid="wf-form-refusal"]').exists()).toBe(false)
    expect(w.text()).not.toMatch(/Station |fact-check:/)
  })

  it('a step refusal whose step is not on the form any more leads with no key; a sentence at the top naming a known step leads with its number and name', async () => {
    const w = await mountNew()
    await w.get('[data-testid="wf-form-name"]').setValue('Facts')
    await type(w, '/fact-sheet')
    await w.get('[data-testid="wf-form-add-step"]').trigger('keydown', { key: 'Enter' })
    await type(w, '/fact-check')
    await w.get('[data-testid="wf-form-add-step"]').trigger('keydown', { key: 'Enter' })
    check.mockResolvedValue({ ok: false, message: 'x', agents: [], refusals: [
      { code: 'after_cycle', message: 'Station fact-check: the steps run in a circle.', step: null },
      { code: 'unknown_thing', message: 'Station gone-step: something is off.', step: 'gone-step' },
    ] })
    await settle()
    const top = w.get('[data-testid="wf-form-refusal"]').findAll('p').map((p) => p.text())
    expect(top).toEqual(['Step 2, Fact check: the steps run in a circle.', 'Something is off.'])
    expect(w.text()).not.toMatch(/Station |gone-step|fact-check:/)
    expect(w.findAll('[data-testid="wf-form-step-refusal"]')).toHaveLength(0)
  })
})

describe('start from an example', () => {
  it('two cards; picking one fills the list with the unresolved step marked by its sentence, and Create stays disabled', async () => {
    const w = await mountNew()
    const cards = w.findAll('[data-testid="wf-form-example"]')
    expect(cards).toHaveLength(2)
    await cards[0].trigger('click')
    expect(w.find('[data-testid="wf-form-examples"]').exists()).toBe(false)
    expect(w.get('[data-testid="wf-form-name"]').element.value).toBe('Weekly numbers report')
    const rows = w.findAll('[data-testid="wf-form-step"]')
    expect(rows).toHaveLength(2)
    expect(rows[0].get('[data-testid="wf-form-step-note"]').text()).toBe('No agent you can open has /collect-numbers. Pick a playbook.')
    expect(rows[1].text()).toContain('ruby')
    await settle()
    expect(check).not.toHaveBeenCalled()
    expect(w.get('[data-testid="wf-form-save"]').attributes('disabled')).toBeDefined()
  })
})

describe('change a workflow', () => {
  const DEF = {
    slug: 'board-brief', name: 'Board brief', stop_owner: null,
    schedule: { cron: '0 9 * * 1', enabled: false },
    stations: [
      { key: 'fetch', agent: 'ruby', playbook: 'draft-note', after: [], when: null, inputs: {}, outputs: { url: 'string' }, check: 'draft-note' },
      { key: 'draft', agent: 'sage', playbook: 'fact-check', after: ['fetch'], when: null, inputs: {}, outputs: {}, check: null,
        instructions: 'Keep it short.', with: { tone: { value: 'plain' }, url: { from: { step: 'fetch', field: 'url' } } } },
    ],
  }
  const FORM = (extra = {}) => ({
    workflow: { id: 'wf_7', slug: 'board-brief', name: 'Board brief' },
    version: { id: 'wfv_2', version_no: 2 },
    definition: DEF,
    limits: { open_runs: 4, waiting_approvals: 2, starts: { count: 10, per: 'hour' } },
    limit_numbers: LIMITS, editable: true, reason: null, message: null, ...extra,
  })

  it('shows the read-only sentence instead of the form when it cannot be changed here', async () => {
    route.params = { slug: 'board-brief' }
    const msg = "This workflow has steps that run side by side, so it can't be changed here."
    setReader({ catalog: async () => CATALOG, form: async () => FORM({ editable: false, reason: 'steps_side_by_side', message: msg }), check })
    const w = mount(WorkflowForm, { global: { stubs } })
    await flushPromises()
    expect(w.get('[data-testid="wf-form-readonly"]').text()).toContain(msg)
    expect(w.find('[data-testid="wf-form-steps"]').exists()).toBe(false)
    expect(w.find('[data-testid="wf-form-save"]').exists()).toBe(false)
  })

  it('prefills, sends the definition back changing only what is drawn, and calls the limits act first, each outcome on its own card', async () => {
    route.params = { slug: 'board-brief' }
    setReader({ catalog: async () => CATALOG, form: async () => FORM(), check })
    http.put.mockResolvedValue({ data: {} })
    const w = mount(WorkflowForm, { global: { stubs } })
    await flushPromises()
    expect(w.get('[data-testid="wf-form-name"]').element.value).toBe('Board brief')
    expect(w.findAll('[data-testid="wf-form-step-title"]').map((t) => t.text())).toEqual(['Fetch', 'Draft'])
    expect(w.get('[data-testid="wf-form-limit-open"]').element.value).toBe('4')
    const rows = w.findAll('[data-testid="wf-form-step"]')
    await rows[1].get('[data-testid="wf-form-step-toggle"]').trigger('click')
    await w.get('[data-testid="wf-form-step-instructions"]').setValue('Keep it shorter.')
    await w.get('[data-testid="wf-form-limit-open"]').setValue('6')
    await settle()
    expect(check).toHaveBeenLastCalledWith(expect.objectContaining({ slug: 'board-brief' }), 'wf_7')
    await w.get('[data-testid="wf-form-save"]').trigger('click')
    await flushPromises()
    expect(http.put.mock.calls.map((c) => c[0])).toEqual([`${B}/wf_7/limits`, `${B}/wf_7`])
    expect(http.put.mock.calls[0][1]).toEqual({ open_runs: 6, waiting_approvals: 2, starts: { count: 10, per: 'hour' } })
    const expected = JSON.parse(JSON.stringify(DEF))
    expected.stations[1].instructions = 'Keep it shorter.'
    expect(http.put.mock.calls[1][1]).toEqual(expected)
    expect(w.get('[data-testid="wf-form-outcome-limits"]').text()).toContain('The new limits are saved.')
    expect(w.get('[data-testid="wf-form-outcome-version"]').text()).toContain('The change is saved as a new version.')
  })
})

describe('the list and the Setup tab (ent#1655)', () => {
  it('the list has a New workflow button; its empty state says Create your first workflow with the button and no "ask an agent"', async () => {
    const { default: WorkflowsList } = await import('../../src/views/enterprise/workflows/WorkflowsList.vue')
    setReader({ list: async () => ({ workflows: [] }) })
    const w = mount(WorkflowsList, { global: { stubs } })
    await flushPromises()
    const empty = w.get('[data-testid="workflow-page-empty"]')
    expect(empty.text()).toContain('Create your first workflow')
    expect(empty.text()).not.toMatch(/ask|agent/i)
    await empty.get('[data-testid="workflow-new-empty"]').trigger('click')
    await w.get('[data-testid="workflow-new"]').trigger('click')
    expect(push.mock.calls).toEqual([['/enterprise/workflows/new'], ['/enterprise/workflows/new']])
  })

  it('Setup has an Edit button to the form and shows a step\'s instructions and values only where the read returns them', async () => {
    const { default: WorkflowSetupTab } = await import('../../src/views/enterprise/workflows/WorkflowSetupTab.vue')
    const { useWorkflowsStore } = await import('../../src/stores/workflows')
    const store = useWorkflowsStore()
    store.setup = { hasLoaded: true, loading: false, error: null, data: {
      describes_version_no: 2, read_only_text: 'Read-only. To change it, ask an agent.', versions: [], may_do: [],
      steps: [
        { key: 'a', name: 'Draft the note', kind: 'ai', agent: 'ruby', skill: 'draft-note' },
        { key: 'b', name: 'Check the facts', kind: 'ai', agent: 'sage', skill: 'fact-check', instructions: 'Check against the changelog only.',
          with: { source: { value: 'CHANGELOG.md' }, text: { from: { step: 'a', step_name: 'Draft the note', field: 'the_note' } } } },
      ],
    } }
    const w = mount(WorkflowSetupTab, { props: { slug: 'release-note' }, global: { stubs } })
    await flushPromises()
    expect(w.findComponent(RouterLinkStub).props('to')).toBe('/enterprise/workflows/release-note/edit')
    expect(w.get('[data-testid="workflow-setup-edit"]').text()).toBe('Edit')
    expect(w.html()).not.toContain('ask an agent')
    const authored = w.findAll('[data-testid="workflow-setup-authored-step"]')
    expect(authored).toHaveLength(1)
    expect(authored[0].get('[data-testid="workflow-setup-instructions"]').text()).toBe('Check against the changelog only.')
    expect(authored[0].findAll('[data-testid="workflow-setup-value"]').map((v) => v.text())).toEqual(['source: CHANGELOG.md', 'text: Draft the note · the note'])
  })

  it("Setup reads each step's fixed_values from the Setup read and shows each as name: value under its instructions", async () => {
    const { default: WorkflowSetupTab } = await import('../../src/views/enterprise/workflows/WorkflowSetupTab.vue')
    const { useWorkflowsStore } = await import('../../src/stores/workflows')
    const store = useWorkflowsStore()
    // The read's shape: instructions (text or null) and fixed_values ({name: value}, {} when none).
    store.setup = { hasLoaded: true, loading: false, error: null, data: {
      describes_version_no: 3, read_only_text: '', versions: [], may_do: [],
      steps: [
        { key: 'a', name: 'Draft the note', kind: 'ai', agent: 'ruby', skill: 'draft-note', instructions: null, fixed_values: {} },
        { key: 'b', name: 'Check the facts', kind: 'ai', agent: 'sage', skill: 'fact-check', instructions: 'Check against the changelog only.',
          fixed_values: { source: 'CHANGELOG.md', max_words: 200 } },
        { key: 'c', name: 'Count', kind: 'ai', agent: 'piper', skill: 'facts-count', instructions: null, fixed_values: { strict: true } },
      ],
    } }
    const w = mount(WorkflowSetupTab, { props: { slug: 'release-note' }, global: { stubs } })
    await flushPromises()
    const authored = w.findAll('[data-testid="workflow-setup-authored-step"]')
    expect(authored).toHaveLength(2)
    expect(authored[0].findAll('dd').map((d) => d.attributes('data-testid'))).toEqual(['workflow-setup-instructions', 'workflow-setup-value', 'workflow-setup-value'])
    expect(authored[0].findAll('[data-testid="workflow-setup-value"]').map((v) => v.text())).toEqual(['source: CHANGELOG.md', 'max words: 200'])
    expect(authored[1].get('dt').text()).toBe('Count')
    expect(authored[1].findAll('[data-testid="workflow-setup-value"]').map((v) => v.text())).toEqual(['strict: true'])
  })
})

// --- who decides, refusal words, "Cannot be undone" at once (ent#1655 deciders) ---
const role = (r, agent, people, message = null) => ({
  role: r, label: r === 'primary' ? `The primary of ${agent}` : `Anyone who approves for ${agent}`,
  people, filled: people.length > 0, message: people.length ? null : message || `Nobody approves for ${agent} yet.`,
})
const withRoles = (rolesBy) => ({
  ...CATALOG,
  agents: CATALOG.agents.map((a) => ({ ...a, approval_roles: rolesBy[a.name] || [] })),
})
const ROLES = {
  piper: [role('primary', 'piper', ['admin']), role('approver', 'piper', [])],
  ruby: [role('primary', 'ruby', []), role('approver', 'ruby', ['dana@example.com'])],
  sage: [role('primary', 'sage', []), role('approver', 'sage', [])],
}
async function add(w, text) {
  await type(w, text)
  await w.get('[data-testid="wf-form-add-step"]').trigger('keydown', { key: 'Enter' })
}

describe('who decides on an approval step (ent#1655)', () => {
  it('offers only filled choices on agents this workflow uses, as "names · label"; defaults to a filled choice on the step above', async () => {
    setReader({ catalog: async () => withRoles(ROLES), check })
    const w = await mountNew()
    await w.get('[data-testid="wf-form-name"]').setValue('Gate')
    await add(w, '/draft')
    await add(w, 'approve')
    const opts = w.findAll('[data-testid="wf-form-decider-option"]')
    // Only ruby (the draft step's agent): piper is filled but this workflow does not use it.
    expect(opts.map((o) => [
      o.findAll('[data-testid="workflow-person"]').map((p) => p.findAll('span').at(-1).text()),
      o.get('[data-testid="wf-form-decider-label"]').text(),
    ])).toEqual([[['dana'], '· Anyone who approves for ruby']])
    expect(opts[0].get('input').attributes('disabled')).toBeUndefined()
    expect(opts[0].get('input').element.checked).toBe(true)
    expect(w.get('[data-testid="wf-form-decider-unfilled-toggle"]').text()).toBe('1 other has nobody to decide yet')
    // The steps offer no agent off the workflow ("Who can start a run" lists every catalog agent by design).
    expect(w.get('[data-testid="wf-form-steps"]').text()).not.toContain('piper')
    // Closed: the people as avatars with short names, the label quiet.
    await w.findAll('[data-testid="wf-form-step-toggle"]')[1].trigger('click')
    const row = w.findAll('[data-testid="wf-form-step"]')[1]
    expect(row.findAll('[data-testid="workflow-person"]').map((p) => [p.attributes('title'), p.findAll('span').at(-1).text()])).toEqual([['dana@example.com', 'dana']])
    expect(row.get('[data-testid="wf-form-step-decider-label"]').text()).toBe('Anyone who approves for ruby')
    await settle()
    expect(check.mock.calls.at(-1)[0].stations[1].approver).toEqual({ role: 'approver', agent: 'ruby' })
  })

  it('a step on another agent, above or below, brings that agent\'s choices in; agents the workflow does not use stay out, filled or not', async () => {
    const extra = ['ada', 'bo', 'cy', 'dee', 'eli'].map((n) => ({ name: n, is_owner: true, running: true, agreement: 'yours', decider: null, agreement_message: '', playbooks: [] }))
    const cat = withRoles(ROLES)
    cat.agents = [...cat.agents, ...extra.map((a) => ({ ...a, approval_roles: [role('primary', a.name, [`${a.name}@example.com`]), role('approver', a.name, [])] }))]
    setReader({ catalog: async () => cat, check })
    const w = await mountNew()
    await add(w, '/draft')
    await add(w, 'approve')
    const labels = () => w.findAll('[data-testid="wf-form-decider-label"]').map((l) => l.text())
    expect(labels()).toEqual(['· Anyone who approves for ruby'])
    await add(w, '/fact-sheet') // piper, below the approval
    await w.findAll('[data-testid="wf-form-step-toggle"]')[1].trigger('click')
    expect(labels()).toEqual(['· The primary of piper', '· Anyone who approves for ruby'])
    const toggle = w.get('[data-testid="wf-form-decider-unfilled-toggle"]')
    expect(toggle.text()).toBe('2 others have nobody to decide yet')
    await toggle.trigger('click')
    const rest = w.findAll('[data-testid="wf-form-decider-unfilled"]')
    expect(rest.map((r) => r.find('span span').text())).toEqual(['Anyone who approves for piper', 'The primary of ruby'])
    expect(rest.every((r) => r.get('input').attributes('disabled') !== undefined)).toBe(true)
    expect(w.text()).not.toMatch(/\b(ada|bo|cy|dee|eli)\b/)
  })

  it('more than six filled on the workflow\'s agents: the first six and "Show all"', async () => {
    const { default: WorkflowFormStep } = await import('@/components/workflows/WorkflowFormStep.vue')
    const many = ['ada', 'bo', 'cy', 'dee', 'eli', 'fay'].map((n) => ({ name: n, is_owner: true, running: true, agreement: 'yours', decider: null, agreement_message: '', playbooks: [pb(`p-${n}`)], approval_roles: [role('primary', n, [`${n}@example.com`])] }))
    const cat = withRoles(ROLES)
    cat.agents = [...cat.agents, ...many]
    const steps = [
      { uid: 'd', kind: 'playbook', name: 'Draft', agent: 'ruby', playbook: 'draft-note', values: [] },
      ...many.map((a) => ({ uid: a.name, kind: 'playbook', name: a.name, agent: a.name, playbook: `p-${a.name}`, values: [] })),
      { uid: 'a', kind: 'approval', name: 'Approve', role: 'approver', agent: 'ruby' },
    ]
    const w = mount(WorkflowFormStep, { props: { step: steps.at(-1), index: steps.length - 1, steps, catalog: cat, open: true }, global: { stubs } })
    expect(w.findAll('[data-testid="wf-form-decider-option"]')).toHaveLength(6)
    await w.get('[data-testid="wf-form-decider-show-all"]').trigger('click')
    expect(w.findAll('[data-testid="wf-form-decider-option"]')).toHaveLength(7)
    expect(w.find('[data-testid="wf-form-decider-show-all"]').exists()).toBe(false)
    expect(w.text()).not.toContain('piper')
  })

  it('a saved step whose decider is now unfilled still shows that choice selected, with its message', async () => {
    const { default: WorkflowFormStep } = await import('@/components/workflows/WorkflowFormStep.vue')
    const cat = withRoles({ ...ROLES, ruby: [role('primary', 'ruby', []), role('approver', 'ruby', [], 'dana left; nobody approves for ruby.')] })
    const steps = [
      { uid: 'd', kind: 'playbook', name: 'Draft', agent: 'ruby', playbook: 'draft-note' },
      { uid: 'a', kind: 'approval', name: 'Approve', role: 'approver', agent: 'ruby' },
    ]
    const w = mount(WorkflowFormStep, { props: { step: steps[1], index: 1, steps, catalog: cat, open: true }, global: { stubs } })
    const opts = w.findAll('[data-testid="wf-form-decider-option"]')
    expect(opts).toHaveLength(1)
    expect(opts[0].get('input').element.checked).toBe(true)
    expect(opts[0].get('[data-testid="wf-form-decider-message"]').text()).toBe('dana left; nobody approves for ruby.')
    // The stale one is not also counted among the folded rest; piper is not this workflow's.
    expect(w.get('[data-testid="wf-form-decider-unfilled-toggle"]').text()).toBe('1 other has nobody to decide yet')
  })

  it('picking another choice sends that role and agent', async () => {
    setReader({ catalog: async () => withRoles(ROLES), check })
    const w = await mountNew()
    await w.get('[data-testid="wf-form-name"]').setValue('Gate')
    await add(w, '/draft')
    await add(w, '/fact-sheet')
    await add(w, 'approve')
    const opts = w.findAll('[data-testid="wf-form-decider-option"]')
    expect(opts[0].get('input').element.checked).toBe(true) // piper, the step right above
    await opts[1].get('input').setValue(true)
    await settle()
    expect(check.mock.calls.at(-1)[0].stations[2].approver).toEqual({ role: 'approver', agent: 'ruby' })
  })

  it('prefers the agent of the step below over the step above (an example puts an approval between two steps)', async () => {
    const cat = withRoles(ROLES)
    cat.examples = [{ id: 'gated', name: 'Gated facts', description: 'Draft, approve, publish.', ready: true, steps: [
      { key: 'd', name: 'Draft', playbook: 'draft-note', resolved: 'prefilled', agent: 'ruby', candidates: ['ruby'], message: null },
      { key: 'a', name: 'Approve', kind: 'approval', resolved: 'person' },
      { key: 'f', name: 'Facts', playbook: 'fact-sheet', resolved: 'prefilled', agent: 'piper', candidates: ['piper'], message: null },
    ] }]
    setReader({ catalog: async () => cat, check })
    const w = await mountNew()
    await w.findAll('[data-testid="wf-form-example"]')[0].trigger('click')
    await settle()
    expect(check.mock.calls.at(-1)[0].stations[1].approver).toEqual({ role: 'primary', agent: 'piper' })
  })

  it('when nobody is filled anywhere it has no decider and says to add the step it releases', async () => {
    setReader({ catalog: async () => withRoles({ piper: [role('primary', 'piper', [])], ruby: [role('approver', 'ruby', [])] }), check })
    const w = await mountNew()
    await add(w, '/draft')
    await add(w, 'approve')
    expect(w.get('[data-testid="wf-form-step-no-decider"]').text()).toBe('Add the step this approval releases, then pick who decides.')
  })

  it('without approval_roles on the catalog it keeps the two plain choices', async () => {
    const w = await mountNew()
    await add(w, '/draft')
    await add(w, 'approve')
    expect(w.find('[data-testid="wf-form-decider-option"]').exists()).toBe(false)
    expect(w.find('[data-testid="wf-form-step-role-approver"]').exists()).toBe(true)
  })
})

// The recorded walk: draft on ruby, fact-check on sage, then "A person approves" —
// nobody decides for ruby or sage, and only piper (not in the workflow) is filled.
const NO_SEAT = { piper: [role('primary', 'piper', ['admin'])], ruby: [role('primary', 'ruby', []), role('approver', 'ruby', [])], sage: [role('primary', 'sage', []), role('approver', 'sage', [])] }
const ADD_RELEASED = 'Add the step this approval releases, then pick who decides.'
const NOBODY_RS = 'Nobody can decide for ruby or sage yet. Give a person the primary or approver seat on one of them.'
const sentStations = () => check.mock.calls.flatMap((c) => c[0].stations)

describe('an approval step with nobody to decide yet (ent#1655)', () => {
  it('has no decider, says to add the step it releases in a quiet sentence, is not checked, and Create says why', async () => {
    setReader({ catalog: async () => withRoles(NO_SEAT), check })
    const w = await mountNew()
    await w.get('[data-testid="wf-form-name"]').setValue('Gate')
    await add(w, '/draft')
    await add(w, '/fact-check')
    await settle()
    check.mockClear()
    await add(w, 'approve')
    await settle()
    const row = w.findAll('[data-testid="wf-form-step"]')[2]
    const quiet = row.get('[data-testid="wf-form-step-no-decider"]')
    expect(quiet.text()).toBe(ADD_RELEASED)
    expect(quiet.classes().join(' ')).not.toMatch(/danger|warning/)
    expect(quiet.attributes('role')).toBeUndefined()
    expect(row.find('[data-testid="wf-form-step-refusal"]').exists()).toBe(false)
    expect(row.findAll('input[type="radio"]').some((r) => r.element.checked)).toBe(false)
    // The steps offer no agent off the workflow ("Who can start a run" lists every catalog agent by design).
    expect(w.get('[data-testid="wf-form-steps"]').text()).not.toContain('piper')
    // The check read is not asked to judge it; Create stays disabled with the sentence as the reason.
    expect(sentStations().some((st) => st.kind === 'approval')).toBe(false)
    expect(w.get('[data-testid="wf-form-save"]').attributes('disabled')).toBeDefined()
    expect(w.get('[data-testid="wf-form-save-reason"]').text()).toBe(ADD_RELEASED)
    // Closed, the same sentence is its quiet line.
    await row.get('[data-testid="wf-form-step-toggle"]').trigger('click')
    expect(w.findAll('[data-testid="wf-form-step-quiet"]')[2].text()).toBe(ADD_RELEASED)
  })

  it("with a step below it, names the workflow's agents nobody decides for", async () => {
    setReader({ catalog: async () => withRoles(NO_SEAT), check })
    const w = await mountNew()
    await w.get('[data-testid="wf-form-name"]').setValue('Gate')
    await add(w, '/draft')
    await add(w, 'approve')
    await add(w, '/fact-check')
    await settle()
    await w.findAll('[data-testid="wf-form-step-toggle"]')[1].trigger('click')
    const row = w.findAll('[data-testid="wf-form-step"]')[1]
    expect(row.get('[data-testid="wf-form-step-no-decider"]').text()).toBe(NOBODY_RS)
    expect(w.get('[data-testid="wf-form-save-reason"]').text()).toBe(NOBODY_RS)
    expect(w.get('[data-testid="wf-form-save"]').attributes('disabled')).toBeDefined()
    expect(sentStations().some((st) => st.kind === 'approval')).toBe(false)
  })

  it('with a filled choice on a workflow agent it starts on it and there is no reason under Create', async () => {
    setReader({ catalog: async () => withRoles(ROLES), check })
    const w = await mountNew()
    await w.get('[data-testid="wf-form-name"]').setValue('Gate')
    await add(w, '/fact-check')
    await add(w, '/draft')
    await add(w, 'approve')
    await settle()
    expect(w.find('[data-testid="wf-form-step-no-decider"]').exists()).toBe(false)
    expect(w.find('[data-testid="wf-form-save-reason"]').exists()).toBe(false)
    expect(check.mock.calls.at(-1)[0].stations[2].approver).toEqual({ role: 'approver', agent: 'ruby' })
  })
})

describe('a decider follows the steps (ent#1655)', () => {
  const approver = () => check.mock.calls.at(-1)[0].stations.find((st) => st.kind === 'approval')?.approver
  async function named(cat) {
    setReader({ catalog: async () => cat, check })
    const w = await mountNew()
    await w.get('[data-testid="wf-form-name"]').setValue('Gate')
    return w
  }

  it('a step added on an agent someone decides for gives an approval with no decider its default', async () => {
    const w = await named(withRoles(NO_SEAT))
    await add(w, '/draft')
    await add(w, 'approve')
    expect(w.find('[data-testid="wf-form-save-reason"]').exists()).toBe(true)
    await add(w, '/fact-sheet') // piper, below
    await settle()
    expect(w.find('[data-testid="wf-form-save-reason"]').exists()).toBe(false)
    expect(approver()).toEqual({ role: 'primary', agent: 'piper' })
  })

  it("removing the step whose agent decides re-defaults the approval to one still in the workflow", async () => {
    const w = await named(withRoles(ROLES))
    await add(w, '/draft')
    await add(w, '/fact-sheet')
    await add(w, 'approve')
    await settle()
    expect(approver()).toEqual({ role: 'primary', agent: 'piper' })
    await w.findAll('[data-testid="wf-form-step-toggle"]')[1].trigger('click')
    await w.get('[data-testid="wf-form-step-remove"]').trigger('click')
    await settle()
    expect(approver()).toEqual({ role: 'approver', agent: 'ruby' })
  })

  it('removing it with nobody left to decide leaves no decider and the sentence', async () => {
    const w = await named(withRoles(NO_SEAT))
    await add(w, '/fact-sheet')
    await add(w, 'approve')
    await add(w, '/draft')
    await settle()
    expect(approver()).toEqual({ role: 'primary', agent: 'piper' })
    await w.findAll('[data-testid="wf-form-step-toggle"]')[0].trigger('click')
    await w.get('[data-testid="wf-form-step-remove"]').trigger('click')
    await settle()
    expect(w.get('[data-testid="wf-form-save-reason"]').text()).toBe('Nobody can decide for ruby yet. Give a person the primary or approver seat on it.')
    expect(w.get('[data-testid="wf-form-save"]').attributes('disabled')).toBeDefined()
  })

  it('re-picking an example step onto an agent someone decides for gives the approval its default', async () => {
    const cat = withRoles(NO_SEAT)
    cat.examples = [{ id: 'x', name: 'Gated', description: 'Approve, then collect.', ready: false, steps: [
      { key: 'a', name: 'Approve', kind: 'approval', resolved: 'person' },
      { key: 'c', name: 'Collect', playbook: 'collect-numbers', resolved: 'unresolved', agent: null, candidates: [], message: 'Pick a playbook.' },
    ] }]
    setReader({ catalog: async () => cat, check })
    const w = await mountNew()
    await w.findAll('[data-testid="wf-form-example"]')[0].trigger('click')
    expect(w.get('[data-testid="wf-form-save-reason"]').text()).toBe('Add the step this approval releases, then pick who decides.')
    const repick = w.get('[data-testid="wf-form-step-repick"]')
    await repick.trigger('focus')
    await repick.setValue('/fact-sheet')
    await repick.trigger('keydown', { key: 'Enter' })
    await settle()
    expect(w.find('[data-testid="wf-form-save-reason"]').exists()).toBe(false)
    expect(approver()).toEqual({ role: 'primary', agent: 'piper' })
  })

  it('a decider picked by hand that is still valid never changes when steps are added or moved', async () => {
    const w = await named(withRoles(ROLES))
    await add(w, '/draft')
    await add(w, '/fact-sheet')
    await add(w, 'approve')
    await w.findAll('[data-testid="wf-form-decider-option"]')[1].get('input').setValue(true) // ruby, by hand
    await add(w, '/fact-sheet')
    await w.findAll('[data-testid="wf-form-step-handle"]')[2].trigger('keydown', { key: 'ArrowUp' })
    await w.findAll('[data-testid="wf-form-step-handle"]')[1].trigger('keydown', { key: 'ArrowUp' })
    await settle()
    expect(check.mock.calls.at(-1)[0].stations[0].kind).toBe('approval')
    expect(approver()).toEqual({ role: 'approver', agent: 'ruby' })
  })
})

describe('a refusal is never a code (ent#1655)', () => {
  async function twoSteps() {
    const w = await mountNew()
    await w.get('[data-testid="wf-form-name"]').setValue('Gate')
    await add(w, '/draft')
    await add(w, 'approve')
    return w
  }
  it('approval_role_unassigned has its own words', async () => {
    const w = await twoSteps()
    check.mockResolvedValue({ ok: false, message: 'x', agents: [], refusals: [
      { code: 'approval_role_unassigned', message: 'Station approve: role_unassigned', step: 'approve', agent: 'ruby' },
    ] })
    await settle()
    expect(w.findAll('[data-testid="wf-form-step"]')[1].get('[data-testid="wf-form-step-refusal"]').text())
      .toBe('Nobody approves for ruby yet. Choose someone else, or give a person the approver seat on ruby.')
    expect(w.text()).not.toMatch(/role_unassigned|Role_unassigned/i)
  })
  it('approval_agent_undeclared has its own words beside the step', async () => {
    const w = await twoSteps()
    check.mockResolvedValue({ ok: false, message: 'x', agents: [], refusals: [
      { code: 'approval_agent_undeclared', message: "Station approve: approver.agent 'piper' is not an agent of this workflow's stations.", step: 'approve', agent: 'piper' },
    ] })
    await settle()
    expect(w.findAll('[data-testid="wf-form-step"]')[1].get('[data-testid="wf-form-step-refusal"]').text())
      .toBe('Pick someone who decides for an agent this workflow uses.')
    expect(w.text()).not.toMatch(/approver\.agent|stations/)
  })
  it("a refusal without words that is not a sentence reads \"This step can't be saved yet.\" with the server's text as its title", async () => {
    const w = await twoSteps()
    check.mockResolvedValue({ ok: false, message: 'x', agents: [], refusals: [
      { code: 'something_new', message: 'Station approve: something_new', step: 'approve' },
      { code: 'other_new', message: 'other_new', step: null },
    ] })
    await settle()
    const r = w.findAll('[data-testid="wf-form-step"]')[1].get('[data-testid="wf-form-step-refusal"]')
    expect(r.text()).toBe("This step can't be saved yet.")
    expect(r.attributes('title')).toBe('Station approve: something_new')
    const top = w.get('[data-testid="wf-form-refusal"]')
    expect(top.text()).toBe("This step can't be saved yet.")
    expect(top.get('p').attributes('title')).toBe('other_new')
    expect(w.text()).not.toMatch(/something_new|Something_new|other_new/)
  })
})

describe('"Cannot be undone" needs an approval directly above (ent#1655)', () => {
  it('shows the sentence at once when no approval step is directly above, and nothing when one is', async () => {
    check.mockImplementation(() => new Promise(() => {})) // the check read never answers
    const w = await mountNew()
    await add(w, '/draft')
    await add(w, '/fact-check')
    await w.get('[data-testid="wf-form-step-irreversible-toggle"]').trigger('click')
    const rows = () => w.findAll('[data-testid="wf-form-step"]')
    expect(rows()[1].get('[data-testid="wf-form-step-refusal"]').text()).toBe("Add 'A person approves' above this step.")
    await add(w, 'approve')
    await w.findAll('[data-testid="wf-form-step-handle"]')[2].trigger('keydown', { key: 'ArrowUp' })
    expect(rows()[2].find('[data-testid="wf-form-step-refusal"]').exists()).toBe(false)
    // A step added after the approved one needs nothing else.
    await add(w, '/fact-sheet')
    expect(rows()[3].find('[data-testid="wf-form-step-refusal"]').exists()).toBe(false)
  })
})

describe('how a run starts (ent#1655)', () => {
  const NOW = new Date(Date.UTC(2026, 11, 14, 15, 29)) // Monday
  async function draftOneStep(w) {
    await w.get('[data-testid="wf-form-name"]').setValue('Morning note')
    await type(w, '/draft')
    await w.get('[data-testid="wf-form-add-step"]').trigger('keydown', { key: 'Enter' })
  }

  it('By hand is the default and sends no schedule; On a schedule sends the chosen days and UTC time, with the switch as enabled', async () => {
    vi.setSystemTime(NOW)
    http.post.mockResolvedValue({ data: { workflow: { id: 'wf_1', slug: 'morning-note' } } })
    const w = await mountNew()
    await draftOneStep(w)
    const card = () => w.get('[data-testid="wf-form-schedule"]')
    expect(card().text()).toContain('How a run starts')
    expect(w.get('[data-testid="wf-form-starts-hand"]').element.checked).toBe(true)
    expect(w.find('[data-testid="wf-form-schedule-often"]').exists()).toBe(false)
    await settle()
    expect('schedule' in check.mock.calls.at(-1)[0]).toBe(false)

    await w.get('[data-testid="wf-form-starts-schedule"]').setValue(true)
    await w.get('[data-testid="wf-form-schedule-often"]').setValue('week')
    await w.get('[data-testid="wf-form-schedule-weekday"]').setValue('5')
    await w.get('[data-testid="wf-form-schedule-time"]').setValue('07:45')
    expect(w.get('[data-testid="wf-form-schedule-time-label"]').text()).toContain('UTC')
    expect(w.get('[data-testid="wf-form-schedule-sentence"]').text()).toBe('Every Friday at 07:45 UTC; the next run is Friday 18 December at 07:45 UTC.')
    expect(w.get('[data-testid="wf-form-schedule-local"]').text()).toMatch(/^(That is .* in your time zone|Your time zone is UTC too\.)/)
    expect(w.get('[data-testid="wf-form-schedule-who"]').text()).toBe('A scheduled run starts in the schedule\'s own name, with no person at the keyboard; it is recorded as scheduled by you.')
    await settle()
    expect(check.mock.calls.at(-1)[0].schedule).toEqual({ cron: '45 7 * * 5', enabled: true })

    await w.get('[data-testid="wf-form-schedule-on"]').trigger('click')
    expect(w.get('[data-testid="wf-form-schedule-sentence"]').text()).toBe('Every Friday at 07:45 UTC, but the schedule is off, so no run starts on its own.')
    await settle()
    await w.get('[data-testid="wf-form-save"]').trigger('click')
    await flushPromises()
    expect(http.post.mock.calls[0][1].schedule).toEqual({ cron: '45 7 * * 5', enabled: false })
    // No cron text, field name or code on screen.
    expect(card().text()).not.toMatch(/\*|cron|enabled|schedule:/)
  })

  it('every weekday and every month (day 1 to 28) map to their days; every hour asks only for the minute', async () => {
    vi.setSystemTime(NOW)
    const w = await mountNew()
    await draftOneStep(w)
    await w.get('[data-testid="wf-form-starts-schedule"]').setValue(true)
    await w.get('[data-testid="wf-form-schedule-often"]').setValue('month')
    const days = w.get('[data-testid="wf-form-schedule-monthday"]').findAll('option').map((o) => o.element.value)
    expect(days[0]).toBe('1')
    expect(days.at(-1)).toBe('28')
    await w.get('[data-testid="wf-form-schedule-monthday"]').setValue('3')
    await w.get('[data-testid="wf-form-schedule-time"]').setValue('06:00')
    await settle()
    expect(check.mock.calls.at(-1)[0].schedule.cron).toBe('0 6 3 * *')
    await w.get('[data-testid="wf-form-schedule-often"]').setValue('weekday')
    await settle()
    expect(check.mock.calls.at(-1)[0].schedule.cron).toBe('0 6 * * 1-5')
    await w.get('[data-testid="wf-form-schedule-often"]').setValue('hour')
    expect(w.find('[data-testid="wf-form-schedule-time"]').exists()).toBe(false)
    await w.get('[data-testid="wf-form-schedule-minute"]').setValue('20')
    await settle()
    expect(check.mock.calls.at(-1)[0].schedule.cron).toBe('20 * * * *')
  })

  const SCHED_DEF = (schedule, withSpec = { tone: { value: 'plain' } }) => ({
    slug: 'brief', name: 'Brief', schedule,
    stations: [{ key: 'draft', name: 'Draft', agent: 'ruby', playbook: 'draft-note', after: [], with: withSpec }],
  })
  const editWith = (def, formExtra = {}) => {
    route.params = { slug: 'brief' }
    setReader({
      catalog: async () => CATALOG, check,
      form: async () => ({ workflow: { id: 'wf_5', slug: 'brief', name: 'Brief' }, definition: def,
        limits: { open_runs: 3, waiting_approvals: 2, starts: { count: 10, per: 'hour' } }, limit_numbers: LIMITS, editable: true, ...formExtra }),
    })
    http.put.mockResolvedValue({ data: {} })
  }

  it('an edit prefills a saved schedule from the latest version', async () => {
    vi.setSystemTime(NOW)
    editWith(SCHED_DEF({ cron: '0 9 * * 1-5', enabled: false }))
    const w = mount(WorkflowForm, { global: { stubs } })
    await flushPromises()
    expect(w.get('[data-testid="wf-form-starts-schedule"]').element.checked).toBe(true)
    expect(w.get('[data-testid="wf-form-schedule-often"]').element.value).toBe('weekday')
    expect(w.get('[data-testid="wf-form-schedule-time"]').element.value).toBe('09:00')
    expect(w.get('[data-testid="wf-form-schedule-on"]').attributes('aria-checked')).toBe('false')
  })

  it('a saved schedule the choices cannot express shows as Custom schedule with the server\'s sentence and is kept byte for byte; By hand drops it', async () => {
    vi.setSystemTime(NOW)
    const sched = { cron: '*/15 8-18 * * 1-5', enabled: true }
    editWith(SCHED_DEF(sched), { schedule_on: true, schedule_text: 'Every 15 minutes in working hours, or by hand, or by an agent.' })
    const w = mount(WorkflowForm, { global: { stubs } })
    await flushPromises()
    const often = w.get('[data-testid="wf-form-schedule-often"]')
    expect(often.element.value).toBe('custom')
    expect(often.find('option:checked').text()).toBe('Custom schedule')
    expect(w.get('[data-testid="wf-form-schedule-sentence"]').text()).toBe('Every 15 minutes in working hours, or by hand, or by an agent.')
    expect(w.get('[data-testid="wf-form-schedule"]').text()).not.toContain('*/15')
    await w.get('[data-testid="wf-form-name"]').setValue('Brief two')
    await settle()
    await w.get('[data-testid="wf-form-save"]').trigger('click')
    await flushPromises()
    expect(http.put.mock.calls.at(-1)[1].schedule).toEqual(sched)
    await w.get('[data-testid="wf-form-starts-hand"]').setValue(true)
    await settle()
    expect('schedule' in check.mock.calls.at(-1)[0]).toBe(false)
  })

  it('choosing On a schedule while a step takes a value from the start names that step before Save; the step says why it cannot', async () => {
    vi.setSystemTime(NOW)
    editWith(SCHED_DEF(undefined, { topic: { start: 'topic' } }))
    const w = mount(WorkflowForm, { global: { stubs } })
    await flushPromises()
    expect(w.find('[data-testid="wf-form-schedule-conflict"]').exists()).toBe(false)
    await w.get('[data-testid="wf-form-step-toggle"]').trigger('click')
    expect(w.get('[data-testid="wf-form-value-start"]').text()).toContain('From the start')
    expect(w.find('[data-testid="wf-form-step-start-off"]').exists()).toBe(false)
    await w.get('[data-testid="wf-form-starts-schedule"]').setValue(true)
    const sentence = 'Step 1, Draft takes a value from the start, and a scheduled run starts with nothing given. Change that value, or start runs by hand.'
    expect(w.get('[data-testid="wf-form-schedule-conflict"]').text()).toBe(sentence)
    expect(w.get('[data-testid="wf-form-save-reason"]').text()).toBe(sentence)
    expect(w.get('[data-testid="wf-form-step-start-off"]').text()).toMatch(/scheduled run/)
    await settle()
    expect(w.get('[data-testid="wf-form-save"]').attributes('disabled')).toBeDefined()
    // Taking the value off clears it.
    await w.get('[data-testid="wf-form-value-start"]').get('button').trigger('click')
    expect(w.find('[data-testid="wf-form-schedule-conflict"]').exists()).toBe(false)
  })

  it('the server\'s refusal still shows as its sentence beside the step', async () => {
    vi.setSystemTime(NOW)
    editWith(SCHED_DEF({ cron: '0 9 * * *', enabled: true }))
    check.mockResolvedValue({ ok: false, message: 'x', agents: [], refusals: [
      { code: 'with_start_on_schedule', step: 'draft', message: 'Station draft: topic takes a start value, but a scheduled run has no starter.' },
    ] })
    const w = mount(WorkflowForm, { global: { stubs } })
    await flushPromises()
    await w.get('[data-testid="wf-form-name"]').setValue('Brief two')
    await settle()
    expect(w.get('[data-testid="wf-form-step-refusal"]').text()).toBe('Topic takes a start value, but a scheduled run has no starter.')
  })

  it('Setup reads a saved schedule in the server\'s own words, which never carry its cron', async () => {
    const { default: WorkflowSetupTab } = await import('../../src/views/enterprise/workflows/WorkflowSetupTab.vue')
    const { useWorkflowsStore } = await import('../../src/stores/workflows')
    const store = useWorkflowsStore()
    store.setup = { hasLoaded: true, loading: false, error: null, data: {
      describes_version_no: 2, read_only_text: '', versions: [], may_do: [],
      steps: [{ key: 'a', name: 'Draft the note', kind: 'ai', agent: 'ruby', skill: 'draft-note' }],
      schedule: { cron: '0 * * * *', enabled: true }, schedule_on: true, schedule_text: 'Every hour on the hour, or by hand, or by an agent.',
      limits: { open_runs: 3, waiting_approvals: 2, starts: { count: 10, per: 'hour' } },
    } }
    const w = mount(WorkflowSetupTab, { props: { slug: 'brief' }, global: { stubs } })
    await flushPromises()
    expect(w.get('[data-testid="workflow-setup-starts"]').text()).toBe('Every hour on the hour, or by hand, or by an agent.')
    expect(w.get('[data-testid="workflow-setup-limit-starts"]').attributes('title')).toBe('Every hour on the hour, or by hand, or by an agent.')
    expect(w.html()).not.toContain('0 * * * *')
  })
})
