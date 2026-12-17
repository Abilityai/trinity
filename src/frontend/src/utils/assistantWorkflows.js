/**
 * ent#1756: the workflows card, as pure functions. The model proposes; the
 * page words every change from its arguments and the saved form, merges an
 * update itself (what the change does not name is sent back as saved), works
 * out the first run, and runs the press: check all, then save in order, stop
 * at the first refusal. Nothing the model wrote about the change is shown.
 */
import { roleWords, plainRefusal, words } from '@/views/enterprise/workflows/workflowForm'
import { cronToChoice, nextRun, scheduleSentence, scheduleState, BY_HAND } from '@/views/enterprise/workflows/workflowSchedule'
import { STARTERS_TITLE, PEOPLE_LINE, AGENTS_LINE } from '@/views/enterprise/workflows/workflowStarters'

const clone = (v) => (v === undefined ? undefined : JSON.parse(JSON.stringify(v)))
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b)

/** ent#1756: the saved version's number, as the form answers it (`version: {id, version_no}`). */
export const versionOf = (form) => Number(form?.version?.version_no)

/** A read the instance answered 404: the workflow is gone (or out of sight). Anything else may be read again. */
export const isGone = (e) => e?.response?.status === 404

/**
 * The steps `set` names that the saved workflow does not have (in
 * `stations_replace`, `stations_remove` or as an `after_key`): such a change
 * is refused in words, never ignored or added at the end.
 */
export function missingSteps(savedDefinition, set = {}) {
  const have = new Set((savedDefinition?.stations || []).map((s) => s.key))
  const missing = []
  for (const r of set.stations_replace || []) if (!have.has(r.key)) missing.push(r.key)
  for (const k of set.stations_remove || []) if (!have.has(k)) missing.push(k)
  for (const r of set.stations_add || []) {
    if (r.after_key != null && !have.has(r.after_key)) missing.push(r.after_key)
    if (r.station?.key != null) have.add(r.station.key)
  }
  return missing
}
export const MISSING_WORDS = 'it names a step the saved workflow does not have; ask the assistant to read it again'

/** The saved definition with only the paths `set` names replaced (R8: unknown keys survive). */
export function mergeUpdate(savedDefinition, set = {}) {
  if (missingSteps(savedDefinition, set).length) throw new Error(MISSING_WORDS)
  const merged = clone(savedDefinition) || {}
  if (set.name !== undefined) merged.name = set.name
  if (set.schedule !== undefined) {
    if (set.schedule === null) delete merged.schedule
    else merged.schedule = clone(set.schedule)
  }
  if (set.starters !== undefined) merged.starters = clone(set.starters)
  let stations = Array.isArray(merged.stations) ? merged.stations : []
  for (const r of set.stations_replace || []) stations = stations.map((s) => (s.key === r.key ? clone(r.station) : s))
  for (const r of set.stations_add || []) {
    const at = r.after_key == null ? 0 : stations.findIndex((s) => s.key === r.after_key) + 1
    stations.splice(at, 0, clone(r.station))
  }
  const gone = new Set(set.stations_remove || [])
  merged.stations = stations.filter((s) => !gone.has(s.key))
  return merged
}

// Settings the card has words for; every other changed key gets the "Other settings" line.
const WORDED = new Set(['key', 'name', 'agent', 'playbook', 'irreversible', 'after', 'kind', 'approver', 'instructions', 'with'])
const OTHER_LINE = 'Other settings change in this step'
const UNDONE = 'Cannot be undone: it runs only after a person says yes, and whoever starts the run or set its schedule cannot be the one who approves it.'

const lower = (t) => String(t || '').replace(/^./, (c) => c.toLowerCase())
const noDot = (t) => String(t || '').trim().replace(/\.+$/, '')
const playbookWords = (s) => (s?.playbook ? `the playbook ${s.playbook}` : 'no playbook named')

// A create's (or an added step's) keys with words of their own; every other key is opened (Must 2).
const STEP_WORDED = new Set(['key', 'name', 'agent', 'playbook', 'irreversible', 'kind', 'approver', 'instructions', 'with', 'when'])
const TOP_WORDED = new Set(['name', 'stations', 'schedule', 'starters', 'limits'])
const pick = (o, skip) => Object.fromEntries(Object.entries(o || {}).filter(([k]) => !skip.has(k)))

function stepRows(s, i, agentLabel, { added = false } = {}) {
  const rows = []
  const name = String(s?.name || '').trim() || 'Unnamed step'
  if (s?.kind === 'approval') rows.push({ text: `${i + 1}. ${name}: ${lower(roleWords(s.approver?.role, agentLabel(s.approver?.agent)))} approves` })
  else rows.push({ text: `${i + 1}. ${name}: runs ${playbookWords(s)} on ${agentLabel(s?.agent)}` })
  if (s?.irreversible) rows.push({ text: UNDONE, strong: true })
  if (s?.instructions || s?.with) rows.push({ text: 'Instructions', open: [s.instructions || '', s.with ? JSON.stringify(s.with, null, 2) : ''].filter(Boolean).join('\n\n') })
  if (s?.when) {
    const w = s.when
    rows.push({ text: w.field ? `Runs only when ${words(w.field)} is ${w.equals === undefined ? '…' : String(w.equals)}.` : 'Runs only on a condition', open: JSON.stringify({ when: w }, null, 2) })
  }
  // A create's diagram draws `after`; an added step's place is otherwise unsaid.
  const rest = pick(s, added ? new Set([...STEP_WORDED].filter((k) => k !== 'after')) : new Set([...STEP_WORDED, 'after']))
  if (Object.keys(rest).length) rows.push({ text: 'Other settings of this step', open: JSON.stringify(rest, null, 2) })
  return rows
}

function otherChanged(before, after) {
  const keys = new Set([...Object.keys(before || {}), ...Object.keys(after || {})])
  const changed = {}
  for (const k of keys) if (!WORDED.has(k) && !same(before?.[k], after?.[k])) changed[k] = after?.[k] ?? null
  return Object.keys(changed).length ? { text: OTHER_LINE, open: JSON.stringify(changed, null, 2) } : null
}

function limitsRows(limits, catalog) {
  const d = catalog?.limits?.defaults || {}
  const open = limits?.open_runs ?? d.open_runs
  const starts = limits?.starts ?? d.starts
  const parts = []
  if (open != null) parts.push(`at most ${open} run${open === 1 ? '' : 's'} open at once`)
  if (starts?.count != null) parts.push(`at most ${starts.count} start${starts.count === 1 ? '' : 's'} ${starts.per === 'day' ? 'a day' : 'an hour'}`)
  if (!parts.length) return [{ text: "Limits: the instance's defaults." }]
  return [{ text: `Limits: ${parts.join(', ')}${limits ? '' : " (the instance's defaults)"}.` }]
}

function startersWords(starters, agentLabel) {
  const agents = (starters || []).map((s) => agentLabel(s?.agent || s)).filter(Boolean)
  return `${PEOPLE_LINE}${agents.length ? `. ${AGENTS_LINE}: ${agents.join(', ')}` : ''}`
}
function startersRows(starters, agentLabel) {
  return [{ text: `${STARTERS_TITLE}: ${startersWords(starters, agentLabel)}.` }]
}
/** The sentence for one schedule block; `customText` only for the schedule it was written for. */
function scheduleWords(schedule, opts, customText = '') {
  if (!schedule || schedule.enabled === false) return BY_HAND
  const state = scheduleState(schedule)
  if (state.choice.often === 'custom' && !customText) return 'A custom schedule.'
  return scheduleSentence(state, { now: opts.now, customText })
}

function scheduleRow(schedule, opts) {
  const w = firstRunWords(schedule, { now: opts.now, tz: opts.tz })
  const rows = [{ text: `Starts: ${scheduleWords(schedule, opts)}`, open: schedule ? JSON.stringify(schedule) : undefined }]
  if (w.row) rows.push({ text: w.row })
  if (w.clockChange) rows.push({ text: w.clockChange })
  return rows
}

/**
 * What one change shows, as rows `{text, open?, strong?}`: `text` is always
 * on screen; `open` (exact values) only behind the line. A create shows every
 * step, who approves, what cannot be undone, when it starts, who may start it
 * and its two limits; an update only what differs.
 */
export function changeRows(change, { saved = null, savedName = '', catalog = null, now = new Date(), tz, customText = '', agentLabel = (a) => a || 'its agent' } = {}) {
  const opts = { now, tz }
  if (change.kind === 'create') {
    const d = change.definition || {}
    return [
      { text: `New workflow: ${d.name || 'Unnamed'}` },
      ...(d.stations || []).flatMap((s, i) => stepRows(s, i, agentLabel)),
      ...scheduleRow(d.schedule, opts),
      ...startersRows(d.starters, agentLabel),
      ...limitsRows(d.limits, catalog),
      ...(Object.keys(pick(d, TOP_WORDED)).length ? [{ text: 'Other settings of this workflow', open: JSON.stringify(pick(d, TOP_WORDED), null, 2) }] : []),
    ]
  }
  if (change.kind !== 'update') {
    const words = { pause: 'Switch off', resume: 'Switch on', archive: 'Archive', restore: 'Restore' }[change.kind]
    const after = { pause: 'No new run starts until it is switched on again.', resume: 'Runs start again.', archive: 'Its schedule stops and no run starts; every run and version is kept.', restore: 'It comes back switched off.' }[change.kind]
    return [{ text: `${words}: ${savedName || 'this workflow'}` }, { text: after }]
  }
  const set = change.set || {}
  const before = saved || {}
  const rows = [{ text: `Changes to ${savedName || 'this workflow'}` }]
  if (missingSteps(before, set).length) {
    return [...rows, { text: `This change cannot be saved: ${MISSING_WORDS}.`, strong: true, refused: true, open: JSON.stringify({ steps: missingSteps(before, set) }) }]
  }
  const merged = mergeUpdate(before, set)
  if (set.name !== undefined && set.name !== before.name) rows.push({ text: `Name: ${before.name || 'unnamed'} → ${set.name}` })
  const index = (key) => merged.stations.findIndex((s) => s.key === key)
  for (const r of set.stations_replace || []) {
    const was = (before.stations || []).find((s) => s.key === r.key) || {}
    const now_ = r.station
    const i = index(r.key)
    rows.push({ text: `Step ${i + 1}, ${now_.name || was.name || 'unnamed'}, changes` })
    if ((now_.name || '') !== (was.name || '')) rows.push({ text: `Name: ${was.name || 'unnamed'} → ${now_.name || 'unnamed'}` })
    if ((now_.agent || '') !== (was.agent || '')) rows.push({ text: `Runs on: ${agentLabel(was.agent)} → ${agentLabel(now_.agent)}` })
    if ((now_.playbook || '') !== (was.playbook || '')) rows.push({ text: 'It runs a different playbook', open: `${was.playbook || ''} → ${now_.playbook || ''}` })
    if (!same(now_.approver, was.approver)) rows.push({ text: `Who approves: ${was.approver ? lower(roleWords(was.approver.role, agentLabel(was.approver.agent))) : 'nobody'} → ${now_.approver ? lower(roleWords(now_.approver.role, agentLabel(now_.approver.agent))) : 'nobody'}` })
    if (Boolean(now_.irreversible) !== Boolean(was.irreversible)) rows.push({ text: now_.irreversible ? UNDONE : 'No longer marked as one that cannot be undone.', strong: Boolean(now_.irreversible) })
    if (!same(now_.instructions, was.instructions) || !same(now_.with, was.with)) rows.push({ text: 'Instructions', open: [now_.instructions || '', now_.with ? JSON.stringify(now_.with, null, 2) : ''].filter(Boolean).join('\n\n') })
    if (!same(now_.after, was.after)) rows.push({ text: 'It waits for different steps', open: JSON.stringify({ after: now_.after ?? null }) })
    const other = otherChanged(was, now_)
    if (other) rows.push(other)
  }
  for (const r of set.stations_add || []) rows.push(...stepRows(r.station, index(r.station?.key), agentLabel, { added: true }).map((row, k) => (k ? row : { ...row, text: `New step ${row.text}` })))
  for (const key of set.stations_remove || []) {
    const was = (before.stations || []).find((s) => s.key === key)
    rows.push({ text: `Removed step: ${was?.name || 'a step'}` })
  }
  if (set.schedule !== undefined && !same(set.schedule, before.schedule ?? null)) {
    // was: the instance's own sentence for the saved schedule; will be: the page's words, never the saved one's
    rows.push({ text: `Starts: ${noDot(customText || scheduleWords(before.schedule, opts))} → ${set.schedule === null ? BY_HAND : scheduleWords(set.schedule, opts)}`, open: JSON.stringify({ was: before.schedule ?? null, will_be: set.schedule }) })
    if (set.schedule) {
      const w = firstRunWords(set.schedule, opts)
      if (w.row) rows.push({ text: w.row })
      if (w.clockChange) rows.push({ text: w.clockChange })
    }
  }
  if (set.starters !== undefined && !same(set.starters, before.starters)) rows.push({ text: `${STARTERS_TITLE}: ${startersWords(before.starters, agentLabel)} → ${startersWords(set.starters, agentLabel)}.` })
  return rows
}

// -- the first run ----------------------------------------------------------

function parts(date, tz) {
  const p = Object.fromEntries(new Intl.DateTimeFormat('en-GB', { timeZone: tz, weekday: 'long', day: 'numeric', month: 'long', year: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })
    .formatToParts(date).map((x) => [x.type, x.value]))
  return p
}
function offsetMinutes(date, tz) {
  const p = parts(date, tz)
  const MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December']
  const asUtc = Date.UTC(Number(p.year), MONTHS.indexOf(p.month), Number(p.day), Number(p.hour), Number(p.minute))
  return Math.round((asUtc - Math.floor(date.getTime() / 60000) * 60000) / 60000)
}

const ownZone = () => {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'
  } catch {
    return 'UTC'
  }
}

/**
 * The first run in the person's own zone, and the clock-change sentence: a
 * schedule is kept in UTC, so where the clocks move, its local time moves too.
 * `customText` is the instance's own sentence for a schedule the page has no words for.
 */
export function firstRunWords(schedule, { now = new Date(), tz = ownZone(), customText = '' } = {}) {
  if (!schedule || schedule.enabled === false) return { line: 'starts by hand', clockChange: '' }
  const choice = cronToChoice(schedule.cron)
  if (!choice) return { line: customText || 'a custom schedule', clockChange: '' }
  const next = nextRun(choice, now)
  if (!next) return { line: customText || 'a custom schedule', clockChange: '' }
  let p
  try {
    p = parts(next, tz)
  } catch {
    tz = 'UTC'
    p = parts(next, tz)
  }
  const line = `first run ${p.weekday} ${p.day} ${p.month} ${p.hour}:${p.minute} your time`
  // The card's row; `line` stays as it is for the answer line.
  const row = `First run: ${p.weekday} ${p.day} ${p.month}, ${p.hour}:${p.minute} your time.`
  let clockChange = ''
  const base = offsetMinutes(next, tz)
  for (let d = 1; d <= 366; d += 1) {
    const probe = new Date(next.getTime() + d * 86400000)
    const off = offsetMinutes(probe, tz)
    if (off !== base) {
      // the day of the change: step back to the first day the new offset holds
      const q = parts(probe, tz)
      let day = probe
      for (let h = 1; h <= 24; h += 1) {
        const back = new Date(probe.getTime() - h * 3600000)
        if (offsetMinutes(back, tz) === base) break
        day = back
      }
      const c = parts(day, tz)
      clockChange = `The clocks change on ${c.weekday} ${c.day} ${c.month} ${c.year}: from then it runs at ${q.hour}:${q.minute} your time.`
      break
    }
  }
  return { line, row, clockChange }
}

// -- the press --------------------------------------------------------------

const TOOL_OF = { pause: 'pause_workflow', resume: 'resume_workflow', archive: 'archive_workflow', restore: 'restore_workflow' }
const DONE_WORD = { create: 'Saved', update: 'Saved', pause: 'Switched off', resume: 'Switched on', archive: 'Archived', restore: 'Restored' }
const MOVED = 'it was changed since the assistant read it; ask the assistant to read it again'
const GONE = 'this workflow no longer exists, or you can no longer see it'
const UNREAD = 'it could not be read just now; try again'
const UNCHECKED = 'it could not be checked just now; try again'
const trimDot = (s) => String(s || '').trim().replace(/\.+$/, '')

/**
 * A save's answer through /tools/confirm. `ok: false` is a refusal in its own
 * words. `ok: true` can still carry the tool's returned failure envelope
 * (`{"success": false, "error", "code"}`, audit.ts `toolFailed`): a refusal too,
 * said in its `error`. A long answer the instance cut does not parse: that is
 * a success, never a refusal.
 */
export function saveRefusal(res) {
  if (!res?.ok) return trimDot(res?.content) || 'the instance refused it'
  let data = null
  try {
    data = JSON.parse(res.content)
  } catch {
    return ''
  }
  if (data && typeof data === 'object' && data.success === false) return trimDot(data.error || data.message) || 'the instance refused it'
  return ''
}

/**
 * The check's answer (`POST /workflows/check`): `{ok, refusals, agents}`. An
 * answer that cannot be read is a refusal, never a pass.
 */
export function checkRefusal(data) {
  if (!data || typeof data !== 'object' || typeof data.ok !== 'boolean') return UNCHECKED
  const r = Array.isArray(data.refusals) ? data.refusals[0] : null
  if (r) return trimDot(plainRefusal(r) || r.message) || 'the instance refused it'
  return data.ok ? '' : trimDot(data.message) || 'the instance refused it'
}

/** Who will be asked to agree: the check's `agents` that are someone else's. */
export const askedLines = (data) => (Array.isArray(data?.agents) ? data.agents : [])
  .filter((a) => a?.agreement === 'asked' && a.message).map((a) => a.message)

/**
 * One press. `call(tool, args)` → `{ok, content}` (through /tools/confirm, as the person);
 * `readForm(workflowId)` → the saved form (throws; a 404 is a gone workflow);
 * `check(body, workflowId)` → the check's answer (POST /workflows/check, as the form does);
 * `record` is kept with the card, index → 'saving' | 'saved', so a reload never sends a save twice;
 * `keep()` writes it down. Returns `{ kind, line, record }` with the answer line the assistant is sent.
 */
export async function pressWorkflows(changes, { call, readForm, check, now = new Date(), tz, record = {}, keep = () => {} }) {
  const n = changes.length
  // The instance's name for every saved workflow once it is read; a create's own.
  const names = changes.map((c) => (c.kind === 'create' ? c.definition?.name : '') || 'this workflow')
  const result = Array(n).fill(null)   // { saved, words } | { refused } | { unsure }
  const forms = Array(n).fill(null)
  const bodies = Array(n).fill(null)
  const say = (failed) => {
    const saved = []; const bad = []; const untried = []; const unsure = []
    result.forEach((r, i) => {
      if (r?.saved) saved.push(failed ? `${DONE_WORD[changes[i].kind]}: ${names[i]}.` : `${DONE_WORD[changes[i].kind]}: ${names[i]}${r.words ? ` (${r.words})` : ''}.`)
      else if (r?.refused) bad.push(`Not saved: ${names[i]}, ${r.refused}.`)
      else if (r?.unsure) unsure.push(`Not sure it was saved: ${names[i]}.`)
      else untried.push(names[i])
    })
    const body = [...saved, ...bad, ...unsure, ...(untried.length && (failed || unsure.length) ? [`Not tried: ${untried.join(', ')}.`] : [])].join(' ')
    if (!failed && !unsure.length) return { kind: 'done', line: `Done: Workflows: ${body}` }
    if (bad.length) return { kind: 'refused', line: `That didn't work: Workflows: ${body}` }
    return { kind: 'unsure', line: `Not sure it worked: Workflows: ${body}` }
  }
  const read = async (i) => {
    try {
      const f = await readForm(changes[i].workflow)
      if (f?.workflow?.name) names[i] = f.workflow.name
      return { form: f }
    } catch (e) {
      return { refused: isGone(e) ? GONE : UNREAD }
    }
  }
  const firstWords = (i) => {
    const c = changes[i]
    if (c.kind === 'create') return firstRunWords(c.definition?.schedule, { now, tz }).line
    if (c.kind === 'update') {
      const sched = bodies[i]?.schedule
      const keepText = c.set?.schedule === undefined ? forms[i]?.schedule_text || '' : ''
      return firstRunWords(sched, { now, tz, customText: keepText }).line
    }
    return ''
  }

  // What a reload left: saved stays saved; a save the reload cut is never sent again.
  for (let i = 0; i < n; i += 1) {
    if (record[i] === 'saved') result[i] = { saved: true, words: '' }
    else if (record[i] === 'saving') {
      let moved = false
      if (changes[i].kind === 'update') {
        const r = await read(i)
        moved = Boolean(r.form) && versionOf(r.form) > changes[i].read_version
      }
      result[i] = moved ? { saved: true, words: '' } : { unsure: true }
    }
  }
  if (result.some((r) => r?.unsure)) return { ...say(false), record }

  // 1. Read and check every change first; nothing is saved if one is refused.
  for (let i = 0; i < n; i += 1) {
    if (result[i]) continue
    const c = changes[i]
    if (c.kind !== 'create') {
      const r = await read(i)
      if (r.refused) {
        result[i] = { refused: r.refused }
        return { ...say(true), record }
      }
      forms[i] = r.form
    }
    if (c.kind === 'create') bodies[i] = c.definition
    else if (c.kind === 'update') {
      if (versionOf(forms[i]) !== c.read_version) {
        result[i] = { refused: MOVED }
        return { ...say(true), record }
      }
      try {
        bodies[i] = mergeUpdate(forms[i].definition, c.set)
      } catch (e) {
        result[i] = { refused: e.message }
        return { ...say(true), record }
      }
    } else continue
    let answer = null
    try {
      answer = await check(bodies[i], c.kind === 'update' ? c.workflow : undefined)
    } catch (e) {
      result[i] = { refused: isGone(e) ? GONE : UNCHECKED }
      return { ...say(true), record }
    }
    const refused = checkRefusal(answer)
    if (refused) {
      result[i] = { refused }
      return { ...say(true), record }
    }
  }

  // 2. Save in order; stop at the first refusal.
  for (let i = 0; i < n; i += 1) {
    if (result[i]) continue
    const c = changes[i]
    let tool, args
    if (c.kind === 'create') [tool, args] = ['declare_workflow', bodies[i]]
    else if (c.kind === 'update') {
      // The version is read again just before the save: a colleague's save in between stops this one.
      const r = await read(i)
      if (r.refused || versionOf(r.form) !== c.read_version) {
        result[i] = { refused: r.refused || MOVED }
        return { ...say(true), record }
      }
      forms[i] = r.form
      bodies[i] = mergeUpdate(r.form.definition, c.set)
      ;[tool, args] = ['save_workflow_version', { workflow_id: c.workflow, ...bodies[i] }]
    } else [tool, args] = [TOOL_OF[c.kind], { workflow_id: c.workflow }]
    record[i] = 'saving'
    keep(record)
    let res
    try {
      res = await call(tool, args)
    } catch {
      res = null
    }
    if (!res) {
      result[i] = { unsure: true }
      return { ...say(false), record }
    }
    const refused = saveRefusal(res)
    if (refused) {
      delete record[i]
      keep(record)
      result[i] = { refused }
      return { ...say(true), record }
    }
    record[i] = 'saved'
    keep(record)
    result[i] = { saved: true, words: firstWords(i) }
  }
  return { ...say(false), record }
}
