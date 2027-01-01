/**
 * ent#1756: what the workflows card shows and does, as pure functions —
 * the merge (an update sends back what it does not name), nothing changed is
 * hidden, a create shows its limits, the first run, and the press.
 */
import { describe, it, expect, vi } from 'vitest'
import { mergeUpdate, changeRows, firstRunWords, pressWorkflows, saveRefusal } from '@/utils/assistantWorkflows'

const saved = {
  slug: 'weekly-report', name: 'Weekly report', unknown_key: { keep: true },
  schedule: { cron: '0 9 * * 1', enabled: true },
  starters: ['scout'],
  stations: [
    { key: 'draft', name: 'Draft', after: [], agent: 'writer', playbook: 'draft-report', instructions: 'Write it short.' },
    { key: 'send', name: 'Send', after: ['draft'], agent: 'mailer', playbook: 'send', irreversible: true },
  ],
}
// The real shapes (enterprise backend/workflow_runs/form.py `form` and `check`; mcp-server audit.ts `toolFailed`).
const form = {
  workflow: { id: 'w1', slug: 'weekly-report', name: 'Weekly report' },
  version: { id: 'v3', version_no: 3, definition_sha: 'abc', created_at: '2026-12-01T00:00:00Z' },
  definition: saved, limits: { open_runs: 2, starts: { count: 4, per: 'hour' } }, limit_numbers: {},
  schedule_on: true, schedule_text: 'Every Monday at 09:00 UTC.', starters: [], editable: true, reason: null, message: null,
}
const moved = { ...form, version: { ...form.version, version_no: 4 } }
const ready = { ok: true, refusals: [], agents: [], message: 'Ready to save.' }
const gone404 = () => Object.assign(new Error('Request failed with status code 404'), { response: { status: 404 } })
const failed500 = () => Object.assign(new Error('Request failed with status code 502'), { response: { status: 502 } })
const toolFailed = (error, code) => ({ ok: true, content: JSON.stringify({ success: false, error, code }) })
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
    expect(shown).not.toMatch(/weekly-report|0 9 \* \* 1|\bw1\b/)
    expect(shown).toMatch(/cannot be undone/i)
  })
})

describe('a create shows its limits (correction 4)', () => {
  it('the instance defaults when none are given', () => {
    const rows = changeRows({ kind: 'create', definition: saved }, { catalog })
    const shown = rows.map((r) => r.text).join('\n')
    expect(shown).toContain('Limits: at most 1 run open at once, at most 10 starts an hour (the instance\'s defaults).')
    expect(shown).toContain('at most 10 starts an hour')
  })
  it('its own when given', () => {
    const rows = changeRows({ kind: 'create', definition: { ...saved, limits: { open_runs: 3, starts: { count: 2, per: 'day' } } } }, { catalog })
    const shown = rows.map((r) => r.text).join('\n')
    expect(shown).toContain('Limits: at most 3 runs open at once, at most 2 starts a day.')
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
  const okCall = () => vi.fn(async () => ({ ok: true, content: '{"id":"w9"}' }))

  it('checks every change first through the check endpoint, then saves in order (item 1, 2)', async () => {
    const call = okCall()
    const check = vi.fn(async () => ready)
    const out = await pressWorkflows([create, upd], { call, readForm: async () => form, check, now, tz: 'Europe/Lisbon', record: {} })
    expect(check.mock.calls.map((c) => c[1])).toEqual([undefined, 'w1'])
    expect(call.mock.calls.map((c) => c[0])).toEqual(['declare_workflow', 'save_workflow_version'])
    expect(out.line).toBe('Done: Workflows: Saved: A (first run Monday 21 December 09:00 your time). Saved: Weekly report (first run Monday 21 December 09:00 your time).')
    const saveArgs = call.mock.calls.find((c) => c[0] === 'save_workflow_version')[1]
    expect(saveArgs.schedule).toEqual(saved.schedule)
    expect(saveArgs.starters).toEqual(saved.starters)
    expect(saveArgs.workflow_id).toBe('w1')
    expect(saveArgs.name).toBe('B2')
  })

  it('a refused check saves nothing, in the check\'s words', async () => {
    const call = okCall()
    const check = vi.fn(async (body, id) => (id ? { ok: false, refusals: [{ code: 'instructions_too_long', message: 'Too long.', step: 'draft', agent: 'writer' }], agents: [], message: '1 thing to fix before this can be saved.' } : ready))
    const out = await pressWorkflows([create, upd], { call, readForm: async () => form, check, now, record: {} })
    expect(call).not.toHaveBeenCalled()
    expect(out.line).toBe("That didn't work: Workflows: Not saved: Weekly report, Instructions are at most 1,200 characters. Not tried: A.")
  })

  it('an answer from the check that cannot be read is a refusal, never a pass (item 2)', async () => {
    const call = okCall()
    for (const answer of [null, 'nope', {}, { refusals: [] }]) {
      const out = await pressWorkflows([create], { call, readForm: async () => form, check: async () => answer, now, record: {} })
      expect(out.kind).toBe('refused')
    }
    const out = await pressWorkflows([create], { call, readForm: async () => form, check: async () => { throw failed500() }, now, record: {} })
    expect(out.line).toBe("That didn't work: Workflows: Not saved: A, it could not be checked just now; try again.")
    expect(call).not.toHaveBeenCalled()
  })

  it('a refusal the tool returns inside ok:true is not announced as saved (item 3)', async () => {
    const call = vi.fn(async (tool) => (tool === 'save_workflow_version' ? toolFailed('Only the workflow\'s owner can save a new version.', 'not_workflow_owner') : { ok: true, content: '{}' }))
    const out = await pressWorkflows([create, upd, third], { call, readForm: async () => form, check: async () => ready, now, tz: 'UTC', record: {} })
    expect(call.mock.calls.map((c) => c[0])).not.toContain('pause_workflow')
    expect(out.line).toBe("That didn't work: Workflows: Saved: A. Not saved: Weekly report, Only the workflow's owner can save a new version. Not tried: Weekly report.")
  })

  it('a long successful answer the instance cut is not a refusal (item 3)', () => {
    expect(saveRefusal({ ok: true, content: '{"id":"w9","definition":{"stations":[{"key":"a"…' })).toBe('')
    expect(saveRefusal(toolFailed('No.', 'x'))).toBe('No')
    expect(saveRefusal({ ok: false, content: 'Refused.' })).toBe('Refused')
  })

  it('reads the version again just before the save and stops if it moved', async () => {
    let reads = 0
    const readForm = async () => { reads += 1; return reads === 1 ? form : moved }
    const call = okCall()
    const out = await pressWorkflows([upd], { call, readForm, check: async () => ready, now, record: {} })
    expect(call).not.toHaveBeenCalled()
    expect(out.line).toMatch(/^That didn't work: Workflows: Not saved: Weekly report, it was changed since the assistant read it/)
  })

  it('the instance\'s name for a pause, never only the one the assistant sent (item 4)', async () => {
    const out = await pressWorkflows([{ kind: 'archive', workflow: 'w1', name: 'Something else' }], { call: okCall(), readForm: async () => form, check: async () => ready, now, record: {} })
    expect(out.line).toBe('Done: Workflows: Archived: Weekly report.')
  })

  it('only a 404 says the workflow no longer exists at the press (item 5)', async () => {
    const call = okCall()
    const g = await pressWorkflows([third], { call, readForm: async () => { throw gone404() }, check: async () => ready, now, record: {} })
    expect(g.line).toContain('this workflow no longer exists')
    const f = await pressWorkflows([third], { call, readForm: async () => { throw failed500() }, check: async () => ready, now, record: {} })
    expect(f.line).toContain('it could not be read just now; try again')
    expect(f.line).not.toContain('no longer exists')
    expect(call).not.toHaveBeenCalled()
  })

  it('a step the saved workflow does not have is refused in words (item 8)', async () => {
    const call = okCall()
    for (const set of [{ stations_replace: [{ key: 'nope', station: { key: 'nope' } }] }, { stations_remove: ['nope'] }, { stations_add: [{ after_key: 'nope', station: { key: 'n2', name: 'N2' } }] }]) {
      const out = await pressWorkflows([{ ...upd, set }], { call, readForm: async () => form, check: async () => ready, now, record: {} })
      expect(out.line).toBe("That didn't work: Workflows: Not saved: Weekly report, it names a step the saved workflow does not have; ask the assistant to read it again.")
      const rows = changeRows({ kind: 'update', set }, { saved, savedName: 'Weekly report' })
      expect(rows.find((r) => r.refused)?.text).toMatch(/cannot be saved: it names a step the saved workflow does not have/)
    }
    expect(call).not.toHaveBeenCalled()
  })

  it('a reload never saves twice', async () => {
    const record = { 0: 'saved', 1: 'saving' }
    const call = okCall()
    const out = await pressWorkflows([create, upd], { call, readForm: async () => form, check: async () => ready, now, record })
    expect(call).not.toHaveBeenCalled()
    expect(out.line).toMatch(/Saved: A\..*Not sure it was saved: Weekly report/)
    const after = await pressWorkflows([upd], { call, readForm: async () => moved, check: async () => ready, now, record: { 0: 'saving' } })
    expect(after.line).toBe('Done: Workflows: Saved: Weekly report.')
  })
})

describe('the words of a step and of an update (items 6, 7)', () => {
  const now = new Date('2026-12-17T16:00:00Z')
  it('each AI or script step names its playbook, on a create and on an added step', () => {
    const shown = changeRows({ kind: 'create', definition: saved }, { catalog }).map((r) => r.text)
    expect(shown).toContain('1. Draft: runs the playbook draft-report on writer')
    const added = changeRows({ kind: 'update', set: { stations_add: [{ after_key: 'draft', station: { key: 'chk', name: 'Check', after: ['draft'], agent: 'scout', playbook: 'check-facts', kind: 'script' } }] } }, { saved, savedName: 'Weekly report' }).map((r) => r.text)
    expect(added).toContain('New step 2. Check: runs the playbook check-facts on scout')
  })
  it('an update shows was and will be for the schedule, the starters and the approver', () => {
    const withApproval = { ...saved, stations: [...saved.stations, { key: 'ok', kind: 'approval', name: 'Approve', after: ['draft'], approver: { role: 'primary', agent: 'mailer' } }] }
    const shown = changeRows({ kind: 'update', set: {
      schedule: { cron: '0 9 * * 2', enabled: true }, starters: [],
      stations_replace: [{ key: 'ok', station: { ...withApproval.stations[2], approver: { role: 'approver', agent: 'mailer' } } }],
    } }, { saved: withApproval, savedName: 'Weekly report', now, customText: 'Every Monday at 09:00 UTC.' }).map((r) => r.text).join('\n')
    expect(shown).toMatch(/Starts: Every Monday at 09:00 UTC → Tuesdays at 09:00 UTC/)
    expect(shown).toContain("Who can start a run: The workflow's owner, its stop owner and admins. These agents too: scout → The workflow's owner, its stop owner and admins.")
    expect(shown).toMatch(/Who approves: .+ → .+/)
  })
  it('a new schedule the page has no words for never borrows the saved schedule\'s sentence', () => {
    const shown = changeRows({ kind: 'update', set: { schedule: { cron: '*/7 3 * * *', enabled: true } } }, { saved, savedName: 'Weekly report', now, customText: 'Every Monday at 09:00 UTC.' }).map((r) => r.text).join('\n')
    expect(shown).toContain('Starts: Every Monday at 09:00 UTC → A custom schedule.')
  })
})

describe('nothing that is saved is hidden, on a create and an added step (Must 2)', () => {
  const step = { key: 'send', name: 'Send', after: ['draft'], agent: 'mailer', playbook: 'send', when: { field: 'ready_to_send', equals: true }, check: { field: 'ok' }, inputs: { to: 'x' }, outputs: ['sent'], extra_flag: 1 }
  const def = { name: 'Report', slug: 'report', stop_owner: 'ada', odd_top: { a: 1 }, stations: [{ key: 'draft', name: 'Draft', after: [], agent: 'writer', playbook: 'draft-report' }, step] }
  it('a create words `when` and opens every other step key and top-level key to its exact values', () => {
    const rows = changeRows({ kind: 'create', definition: def }, { catalog })
    const when = rows.find((r) => r.text.startsWith('Runs only when'))
    expect(when.text).toBe('Runs only when ready to send is true.')
    expect(JSON.parse(when.open)).toEqual({ when: step.when })
    const other = rows.find((r) => r.text === 'Other settings of this step')
    expect(JSON.parse(other.open)).toEqual({ check: step.check, inputs: step.inputs, outputs: step.outputs, extra_flag: 1 })
    const top = rows.find((r) => r.text === 'Other settings of this workflow')
    expect(JSON.parse(top.open)).toEqual({ slug: 'report', stop_owner: 'ada', odd_top: { a: 1 } })
  })
  it('an added step shows the same lines', () => {
    const rows = changeRows({ kind: 'update', set: { stations_add: [{ after_key: 'send', station: { ...step, key: 'send2', after: ['send'] } }] } }, { saved, savedName: 'Weekly report' })
    expect(rows.map((r) => r.text)).toContain('Runs only when ready to send is true.')
    const other = rows.find((r) => r.text === 'Other settings of this step')
    expect(JSON.parse(other.open)).toMatchObject({ check: step.check, inputs: step.inputs, outputs: step.outputs, extra_flag: 1, after: ['send'] })
  })
})

describe('the wording, in the reviewer\'s words (item 6)', () => {
  const now = new Date('2026-12-17T16:00:00Z')
  const appr = { key: 'ok', kind: 'approval', name: 'Approve', after: ['draft'], approver: { role: 'primary', agent: 'writer' } }
  it('the approver mid-sentence starts lower-case, on a step and in Who approves', () => {
    const shown = changeRows({ kind: 'create', definition: { ...saved, stations: [saved.stations[0], appr] } }, { catalog }).map((r) => r.text)
    expect(shown).toContain('2. Approve: the primary of writer approves')
    const upd = changeRows({ kind: 'update', set: { stations_replace: [{ key: 'ok', station: { ...appr, approver: { role: 'primary', agent: 'mailer' } } }] } }, { saved: { ...saved, stations: [saved.stations[0], appr] }, savedName: 'W' }).map((r) => r.text)
    expect(upd).toContain('Who approves: the primary of writer → the primary of mailer')
  })
  it('limits: one full stop, after the bracket; the fallback said once', () => {
    expect(changeRows({ kind: 'create', definition: saved }, { catalog }).map((r) => r.text)).toContain("Limits: at most 1 run open at once, at most 10 starts an hour (the instance's defaults).")
    expect(changeRows({ kind: 'create', definition: saved }, { catalog: null }).map((r) => r.text)).toContain("Limits: the instance's defaults.")
  })
  it('no full stop inside before → after; the starters row ends with one', () => {
    const shown = changeRows({ kind: 'update', set: { schedule: { cron: '0 9 * * 1', enabled: true }, starters: ['scout'] } }, { saved: { ...saved, schedule: undefined, starters: [] }, savedName: 'W', now }).map((r) => r.text)
    const starts = shown.find((t) => t.startsWith('Starts: '))
    expect(starts).toMatch(/^Starts: A person starts each run → \S/)
    expect(starts).not.toMatch(/\. →/)
    expect(shown).toContain("Who can start a run: The workflow's owner, its stop owner and admins → The workflow's owner, its stop owner and admins. These agents too: scout.")
  })
  it('the first run row', () => {
    const shown = changeRows({ kind: 'create', definition: saved }, { catalog, now, tz: 'Europe/Lisbon' }).map((r) => r.text)
    expect(shown).toContain('First run: Monday 21 December, 09:00 your time.')
    expect(firstRunWords(saved.schedule, { now, tz: 'Europe/Lisbon' }).line).toBe('first run Monday 21 December 09:00 your time')
  })
})

describe('the saved definitions here are the instance\'s shape (item 7)', () => {
  it('a definition\'s starters are agent names (declaration.py: else starters_invalid)', () => {
    expect(saved.starters.every((s) => typeof s === 'string')).toBe(true)
  })
})
