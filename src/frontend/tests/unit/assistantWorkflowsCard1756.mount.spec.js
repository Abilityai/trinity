// @vitest-environment jsdom
/**
 * ent#1756: the workflows card, mounted. Drawn from its arguments and the
 * saved form; a version that moved blocks the press; the press is emitted.
 */
import { describe, it, expect, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import AssistantWorkflowsCard from '@/components/assistant/AssistantWorkflowsCard.vue'

const saved = {
  slug: 'weekly-report', name: 'Weekly report', schedule: { cron: '0 9 * * 1', enabled: true }, starters: [],
  stations: [{ key: 'draft', name: 'Draft', after: [], agent: 'writer', playbook: 'draft-report', check: 'a' }],
}
const createEntry = () => ({ id: 'c1', state: 'open', card: { action: 'workflows', changes: [{ kind: 'create', definition: {
  ...saved, stations: [...saved.stations, { key: 'ok', kind: 'approval', name: 'Approve', after: ['draft'], approver: { role: 'approver', agent: 'mailer' } },
    { key: 'send', name: 'Send', after: ['ok'], agent: 'mailer', playbook: 'send-mail', irreversible: true }] } }] } })
const updateEntry = () => ({ id: 'c2', state: 'open', card: { action: 'workflows', changes: [{ kind: 'update', workflow: 'w1', name: 'Weekly report', read_version: 3,
  set: { stations_replace: [{ key: 'draft', station: { ...saved.stations[0], check: 'b' } }] } }] } })
const opts = { now: new Date('2026-12-17T16:00:00Z'), tz: 'Europe/Lisbon' }
// The real shapes (enterprise backend/workflow_runs/form.py `form` and `check`).
const formOf = (version_no, name = 'Weekly report') => ({
  workflow: { id: 'w1', slug: 'weekly-report', name }, version: { id: `v${version_no}`, version_no, definition_sha: 'x', created_at: '2026-12-01T00:00:00Z' },
  definition: saved, limits: {}, limit_numbers: {}, schedule_on: true, schedule_text: 'Every Monday at 09:00 UTC.', starters: [], editable: true, reason: null, message: null,
})
const ready = { ok: true, refusals: [], agents: [], message: 'Ready to save.' }
const err = (status) => Object.assign(new Error(`status ${status}`), { response: { status } })
const saveBtn = (w) => w.get('[data-testid="assistant-workflows-save"]')

describe('the workflows card (ent#1756)', () => {
  it('a create: every step, what cannot be undone, the first run and the limits, no slugs or cron', async () => {
    const w = mount(AssistantWorkflowsCard, { props: { entry: createEntry(), live: true, readCatalog: async () => ({ limits: { defaults: { open_runs: 1, starts: { count: 10, per: 'hour' } } } }), ...opts } })
    await flushPromises()
    const text = w.text()
    expect(text).toContain('New workflow: Weekly report')
    expect(text).toContain('2. Approve: anyone who approves for mailer approves')
    expect(text).toMatch(/Cannot be undone/)
    expect(text).toContain('First run: Monday 21 December, 09:00 your time.')
    expect(text).toContain('The clocks change on Sunday 28 March 2027')
    expect(text).toContain("Limits: at most 1 run open at once, at most 10 starts an hour (the instance's defaults).")
    expect(text).not.toMatch(/weekly-report|0 9 \* \* 1/)
    expect(text).toContain('runs the playbook send-mail on mailer')
  })

  it('an update reads the saved form and shows a changed setting it has no words for', async () => {
    const readForm = vi.fn(async () => formOf(3))
    const w = mount(AssistantWorkflowsCard, { props: { entry: updateEntry(), live: true, readForm, check: async () => ready, ...opts } })
    await flushPromises()
    expect(readForm).toHaveBeenCalledWith('w1')
    expect(w.text()).toContain('Other settings change in this step')
    expect(w.text()).not.toContain('"check"')
    await w.get('[data-testid="assistant-workflows-open"]').trigger('click')
    expect(w.get('[data-testid="assistant-workflows-values"]').text()).toContain('"check": "b"')
    await w.get('[data-testid="assistant-workflows-save"]').trigger('click')
    expect(w.emitted('press')).toHaveLength(1)
  })

  it('a workflow changed since it was read cannot be pressed', async () => {
    const w = mount(AssistantWorkflowsCard, { props: { entry: updateEntry(), live: true, readForm: async () => formOf(4), check: async () => ready, ...opts } })
    await flushPromises()
    expect(w.find('[data-testid="assistant-workflows-moved"]').exists()).toBe(true)
    expect(w.get('[data-testid="assistant-workflows-save"]').attributes('disabled')).toBeDefined()
  })

  it('a replayed card reads nothing', async () => {
    const readForm = vi.fn()
    mount(AssistantWorkflowsCard, { props: { entry: { ...updateEntry(), state: 'done' }, live: false, readForm, ...opts } })
    await flushPromises()
    expect(readForm).not.toHaveBeenCalled()
  })

  it('a form at the version it was read is not moved (item 1)', async () => {
    const w = mount(AssistantWorkflowsCard, { props: { entry: updateEntry(), live: true, readForm: async () => formOf(3), check: async () => ready, ...opts } })
    await flushPromises()
    expect(w.find('[data-testid="assistant-workflows-moved"]').exists()).toBe(false)
    expect(saveBtn(w).attributes('disabled')).toBeUndefined()
  })

  it('a pause names the workflow as the instance does, not as the assistant sent it (item 4)', async () => {
    const entry = { id: 'c3', state: 'open', card: { action: 'workflows', changes: [{ kind: 'archive', workflow: 'w1', name: 'Workflow A' }] } }
    const w = mount(AssistantWorkflowsCard, { props: { entry, live: true, readForm: async () => formOf(3, 'Workflow B'), ...opts } })
    await flushPromises()
    expect(w.text()).toContain('Archive: Workflow B')
    expect(w.text()).not.toContain('Workflow A')
  })

  it('until the read is back it says so and the button is off; a failed read offers to read again; only a 404 says gone (item 5)', async () => {
    let release
    const pending = new Promise((r) => { release = r })
    const entry = { id: 'c3', state: 'open', card: { action: 'workflows', changes: [{ kind: 'pause', workflow: 'w1', name: 'A' }] } }
    let calls = 0
    const readForm = vi.fn(async () => { calls += 1; if (calls === 1) { await pending; throw err(502) } return formOf(3) })
    const w = mount(AssistantWorkflowsCard, { props: { entry, live: true, readForm, ...opts } })
    await flushPromises()
    expect(w.find('[data-testid="assistant-workflows-reading"]').exists()).toBe(true)
    expect(saveBtn(w).attributes('disabled')).toBeDefined()
    release()
    await flushPromises()
    expect(w.text()).toContain('could not be read just now')
    expect(w.find('[data-testid="assistant-workflows-gone"]').exists()).toBe(false)
    expect(saveBtn(w).attributes('disabled')).toBeDefined()
    await w.get('[data-testid="assistant-workflows-read-again"]').trigger('click')
    await flushPromises()
    expect(w.text()).toContain('Switch off: Weekly report')
    expect(saveBtn(w).attributes('disabled')).toBeUndefined()
    const g = mount(AssistantWorkflowsCard, { props: { entry, live: true, readForm: async () => { throw err(404) }, ...opts } })
    await flushPromises()
    expect(g.find('[data-testid="assistant-workflows-gone"]').exists()).toBe(true)
  })

  it('the check runs once when drawn: its refusals turn the button off; another owner\'s agreement is shown', async () => {
    const check = vi.fn(async () => ({ ok: false, refusals: [{ code: 'agent_not_running', message: 'x', step: 'send', agent: 'mailer' }],
      agents: [{ agent: 'mailer', steps: ['send'], agreement: 'asked', decider: 'ana', message: 'ana is asked to agree for mailer.' }], message: '1 thing to fix before this can be saved.' }))
    const w = mount(AssistantWorkflowsCard, { props: { entry: createEntry(), live: true, check, ...opts } })
    await flushPromises()
    expect(check).toHaveBeenCalledTimes(1)
    expect(w.get('[data-testid="assistant-workflows-refused"]').text()).toBe('Cannot be saved yet: Start mailer, then save again.')
    expect(w.get('[data-testid="assistant-workflows-asked"]').text()).toContain('ana is asked to agree for mailer.')
    expect(saveBtn(w).attributes('disabled')).toBeDefined()
    // a merged update is checked against its workflow
    const check2 = vi.fn(async () => ready)
    mount(AssistantWorkflowsCard, { props: { entry: updateEntry(), live: true, readForm: async () => formOf(3), check: check2, ...opts } })
    await flushPromises()
    expect(check2).toHaveBeenCalledTimes(1)
    expect(check2.mock.calls[0][1]).toBe('w1')
    expect(check2.mock.calls[0][0].stations[0].check).toBe('b')
  })
})

describe('a reload during a press (Must 3)', () => {
  for (const mark of ['saved', 'saving']) {
    it(`a change the record marks ${mark} is not "changed since the assistant read it": the press finishes`, async () => {
      const entry = { ...updateEntry(), record: { 0: mark } }
      const w = mount(AssistantWorkflowsCard, { props: { entry, live: true, readForm: async () => formOf(4), check: async () => ready, ...opts } })
      await flushPromises()
      expect(w.find('[data-testid="assistant-workflows-moved"]').exists()).toBe(false)
      expect(w.text()).not.toContain('changed since the assistant read it')
      expect(saveBtn(w).attributes('disabled')).toBeUndefined()
      expect(w.emitted('press')).toHaveLength(1)
    })
  }
})

describe('the heading takes the name read from the instance (Must 4)', () => {
  it('emits the read name, never the model\'s', async () => {
    const entry = { id: 'c3', state: 'open', card: { action: 'workflows', changes: [{ kind: 'archive', workflow: 'w1', name: 'Something else' }] } }
    const w = mount(AssistantWorkflowsCard, { props: { entry, live: true, readForm: async () => formOf(3, 'Payroll export'), ...opts } })
    await flushPromises()
    expect(w.emitted('named').at(-1)[0]).toEqual(['Payroll export'])
    expect(w.text()).not.toContain('Something else')
  })
})
