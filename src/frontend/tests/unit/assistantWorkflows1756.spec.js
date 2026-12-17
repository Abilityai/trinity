/**
 * ent#1756: what the workflows card shows and does, as pure functions —
 * the merge (an update sends back what it does not name), nothing changed is
 * hidden, a create shows its limits, the first run, and the press.
 */
import { describe, it, expect, vi } from 'vitest'
import { mergeUpdate, changeRows, firstRunWords, pressWorkflows } from '@/utils/assistantWorkflows'

const saved = {
  slug: 'weekly-report', name: 'Weekly report', unknown_key: { keep: true },
  schedule: { cron: '0 9 * * 1', enabled: true },
  starters: [{ agent: 'scout' }],
  stations: [
    { key: 'draft', name: 'Draft', after: [], agent: 'writer', playbook: 'draft-report', instructions: 'Write it short.' },
    { key: 'send', name: 'Send', after: ['draft'], agent: 'mailer', playbook: 'send', irreversible: true },
  ],
}
const form = { workflow: { id: 'w1', name: 'Weekly report' }, version_no: 3, definition: saved, limits: { open_runs: 2, starts: { count: 4, per: 'hour' } } }
const catalog = { limits: { defaults: { open_runs: 1, starts: { count: 10, per: 'hour' } } } }

describe('an update is merged in the card (T2)', () => {
  it('sends back the schedule and the starters it does not name, unchanged', () => {
    const merged = mergeUpdate(saved, { name: 'Monday report' })
    expect(merged.schedule).toEqual(saved.schedule)
    expect(merged.starters).toEqual(saved.starters)
    expect(merged.unknown_key).toEqual({ keep: true })
    expect(merged.name).toBe('Monday report')
    expect(merged.stations).toEqual(saved.stations)
  })
  it('replaces, adds and removes steps by key; null schedule removes it', () => {
    const merged = mergeUpdate(saved, {
      schedule: null, starters: [],
      stations_replace: [{ key: 'draft', station: { ...saved.stations[0], instructions: 'Longer.' } }],
      stations_add: [{ after_key: null, station: { key: 'fetch', name: 'Fetch', after: [], agent: 'scout', playbook: 'fetch' } }],
      stations_remove: ['send'],
    })
    expect(merged.schedule).toBeUndefined()
    expect(merged.starters).toEqual([])
    expect(merged.stations.map((s) => s.key)).toEqual(['fetch', 'draft'])
    expect(merged.stations[1].instructions).toBe('Longer.')
  })
})

describe('nothing that changes is hidden (correction 1)', () => {
  it('a changed setting with no words still gets a visible line that opens to its values', () => {
    const rows = changeRows({ kind: 'update', set: { stations_replace: [{ key: 'draft', station: { ...saved.stations[0], when: { field: 'ok', equals: true } } }] } }, { saved, catalog })
    const other = rows.find((r) => r.text === 'Other settings change in this step')
    expect(other).toBeTruthy()
    expect(other.open).toContain('when')
  })
  it('changed instructions show behind an Instructions line, not as a count', () => {
    const rows = changeRows({ kind: 'update', set: { stations_replace: [{ key: 'draft', station: { ...saved.stations[0], instructions: 'Longer.' } }] } }, { saved, catalog })
    const line = rows.find((r) => r.text === 'Instructions')
    expect(line.open).toContain('Longer.')
  })
  it('no ids, keys, slugs or cron text outside the opened lines', () => {
    const rows = changeRows({ kind: 'create', definition: saved }, { catalog })
    const shown = rows.map((r) => r.text).join('\n')
    expect(shown).not.toMatch(/weekly-report|draft-report|0 9 \* \* 1|\bw1\b/)
    expect(shown).toMatch(/cannot be undone/i)
  })
})

describe('a create shows its limits (correction 4)', () => {
  it('the instance defaults when none are given', () => {
    const rows = changeRows({ kind: 'create', definition: saved }, { catalog })
    const shown = rows.map((r) => r.text).join('\n')
    expect(shown).toContain('At most 1 run open at once')
    expect(shown).toContain('at most 10 starts an hour')
  })
  it('its own when given', () => {
    const rows = changeRows({ kind: 'create', definition: { ...saved, limits: { open_runs: 3, starts: { count: 2, per: 'day' } } } }, { catalog })
    const shown = rows.map((r) => r.text).join('\n')
    expect(shown).toContain('At most 3 runs open at once')
    expect(shown).toContain('at most 2 starts a day')
  })
})

describe('the card works out the first run (correction 3)', () => {
  const now = new Date('2026-12-17T16:00:00Z')
  it('in the person\'s zone', () => {
    expect(firstRunWords({ cron: '0 9 * * 1', enabled: true }, { now, tz: 'Europe/Lisbon' }).line).toBe('first run Monday 21 December 09:00 your time')
  })
  it('with the clock-change sentence when the clocks move', () => {
    const w = firstRunWords({ cron: '0 9 * * 1', enabled: true }, { now, tz: 'Europe/Lisbon' })
    expect(w.clockChange).toMatch(/^The clocks change on Sunday 28 March 2027: from then it runs at 10:00 your time\.$/)
    expect(firstRunWords({ cron: '0 9 * * 1', enabled: true }, { now, tz: 'Asia/Tokyo' }).clockChange).toBe('')
  })
  it('by hand, and the instance\'s sentence for a schedule the page has no words for', () => {
    expect(firstRunWords(null, { now }).line).toBe('starts by hand')
    expect(firstRunWords({ cron: '0 9 * * 1', enabled: false }, { now }).line).toBe('starts by hand')
    expect(firstRunWords({ cron: '*/7 3 * * *', enabled: true }, { now, customText: 'Every 7 minutes in hour 3.' }).line).toBe('Every 7 minutes in hour 3.')
  })
})

describe('the press (T1)', () => {
  const now = new Date('2026-12-17T16:00:00Z')
  const create = { kind: 'create', definition: { name: 'A', stations: [{ key: 'a' }], schedule: { cron: '0 9 * * 1', enabled: true } } }
  const upd = { kind: 'update', workflow: 'w1', name: 'B', read_version: 3, set: { name: 'B2' } }
  const third = { kind: 'pause', workflow: 'w3', name: 'C' }

  it('checks every change first, then saves in order', async () => {
    const calls = []
    const call = vi.fn(async (tool, args) => { calls.push(tool); return { ok: true, content: '{"ok":true,"refusals":[]}' } })
    const readForm = vi.fn(async () => form)
    const out = await pressWorkflows([create, upd], { call, readForm, now, tz: 'Europe/Lisbon', record: {} })
    expect(calls).toEqual(['check_workflow', 'check_workflow', 'declare_workflow', 'save_workflow_version'])
    expect(out.line).toBe('Done: Workflows: Saved: A (first run Monday 21 December 09:00 your time). Saved: B2 (first run Monday 21 December 09:00 your time).')
    // the update sent back the saved schedule and starters it did not name
    const saveArgs = call.mock.calls.find((c) => c[0] === 'save_workflow_version')[1]
    expect(saveArgs.schedule).toEqual(saved.schedule)
    expect(saveArgs.starters).toEqual(saved.starters)
    expect(saveArgs.workflow_id).toBe('w1')
  })

  it('a refused check saves nothing', async () => {
    const call = vi.fn(async (tool, args) => (tool === 'check_workflow' && args.workflow_id ? { ok: true, content: '{"refusals":[{"code":"instructions_too_long"}]}' } : { ok: true, content: '{}' }))
    const out = await pressWorkflows([create, upd], { call, readForm: async () => form, now, record: {} })
    expect(call.mock.calls.map((c) => c[0])).toEqual(['check_workflow', 'check_workflow'])
    expect(out.line).toBe("That didn't work: Workflows: Not saved: B2, Instructions are at most 1,200 characters. Not tried: A.")
  })

  it('stops at the first refused save', async () => {
    const call = vi.fn(async (tool) => (tool === 'save_workflow_version' ? { ok: false, content: 'Refused.' } : { ok: true, content: '{}' }))
    const out = await pressWorkflows([create, upd, third], { call, readForm: async () => form, now, tz: 'UTC', record: {} })
    expect(call.mock.calls.map((c) => c[0])).not.toContain('pause_workflow')
    expect(out.line).toBe("That didn't work: Workflows: Saved: A. Not saved: B2, Refused. Not tried: C.")
  })

  it('reads the version again just before the save and stops if it moved', async () => {
    let reads = 0
    const readForm = async () => { reads += 1; return reads === 1 ? form : { ...form, version_no: 4 } }
    const call = vi.fn(async () => ({ ok: true, content: '{}' }))
    const out = await pressWorkflows([upd], { call, readForm, now, record: {} })
    expect(call.mock.calls.map((c) => c[0])).toEqual(['check_workflow'])
    expect(out.line).toMatch(/^That didn't work: Workflows: Not saved: B2, it was changed since the assistant read it/)
  })

  it('a reload never saves twice', async () => {
    const record = { 0: 'saved', 1: 'saving' }
    const call = vi.fn(async () => ({ ok: true, content: '{}' }))
    const out = await pressWorkflows([create, upd], { call, readForm: async () => form, now, record })
    expect(call.mock.calls.map((c) => c[0])).not.toContain('declare_workflow')
    expect(call.mock.calls.map((c) => c[0])).not.toContain('save_workflow_version')
    expect(out.line).toMatch(/Saved: A\..*Not sure it was saved: B2/)
  })
})
