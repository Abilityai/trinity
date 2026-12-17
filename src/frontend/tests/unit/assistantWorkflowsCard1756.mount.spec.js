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

describe('the workflows card (ent#1756)', () => {
  it('a create: every step, what cannot be undone, the first run and the limits, no slugs or cron', async () => {
    const w = mount(AssistantWorkflowsCard, { props: { entry: createEntry(), live: true, readCatalog: async () => ({ limits: { defaults: { open_runs: 1, starts: { count: 10, per: 'hour' } } } }), ...opts } })
    await flushPromises()
    const text = w.text()
    expect(text).toContain('New workflow: Weekly report')
    expect(text).toContain('Anyone who approves for mailer approves')
    expect(text).toMatch(/Cannot be undone/)
    expect(text).toContain('first run Monday 21 December 09:00 your time')
    expect(text).toContain('The clocks change on Sunday 28 March 2027')
    expect(text).toContain('At most 1 run open at once, at most 10 starts an hour')
    expect(text).not.toMatch(/weekly-report|draft-report|send-mail|0 9 \* \* 1/)
  })

  it('an update reads the saved form and shows a changed setting it has no words for', async () => {
    const readForm = vi.fn(async () => ({ version_no: 3, definition: saved }))
    const w = mount(AssistantWorkflowsCard, { props: { entry: updateEntry(), live: true, readForm, ...opts } })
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
    const w = mount(AssistantWorkflowsCard, { props: { entry: updateEntry(), live: true, readForm: async () => ({ version_no: 4, definition: saved }), ...opts } })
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
})
