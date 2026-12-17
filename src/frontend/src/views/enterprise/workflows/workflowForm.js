/**
 * The create-and-change form's model (trinity-enterprise#1655): the steps a
 * person draws, and the declaration the form sends. Pure functions, so the
 * page and the tests read one translation.
 *
 * The form writes strictly sequential workflows (each step runs after the one
 * above it). The step key and the workflow slug are made from the names and
 * never shown. On an edit every key the form does not draw (`check`,
 * `inputs`, `stop_owner`) travels back untouched, so an unchanged workflow
 * sends back the definition it read. A value taken from the start is drawn
 * (it can be taken off, not added) and goes back as it was read; the
 * `schedule` block is the "How a run starts" section's (workflowSchedule.js),
 * `starters` the "Who can start a run" section's (workflowStarters.js).
 */

import { STARTER_CODES } from './workflowStarters'

let seq = 0
export const uid = () => `s${++seq}`

/** Words → a key the declaration accepts (`a-z0-9-`, at most 63). */
export function slugify(text, fallback = 'step') {
  const s = String(text || '')
    .toLowerCase()
    .normalize('NFKD')
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 63)
    .replace(/-+$/, '')
  return s || fallback
}

/** Words → a parameter / result field name (`a-z_0-9`). */
export function fieldName(text) {
  const s = String(text || '')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '_')
    .replace(/^_+|_+$/g, '')
    .slice(0, 63)
  return /^[a-z_]/.test(s) ? s : s ? `_${s}`.slice(0, 63) : ''
}

/** A field name in plain words: `word_count` → "word count". */
export const words = (name) => String(name || '').replace(/_/g, ' ')

/** The keys an approval step is declared with; anything else is refused on it. */
const APPROVAL_KEYS = new Set(['key', 'kind', 'approver', 'after', 'when', 'name'])

/** The roles an approval step accepts, in plain words. */
export const APPROVER_ROLES = [
  { role: 'approver', words: (agent) => `Anyone who approves for ${agent}` },
  { role: 'primary', words: (agent) => `The primary of ${agent}` },
]
export function roleWords(role, agent) {
  const r = APPROVER_ROLES.find((x) => x.role === role)
  if (r) return r.words(agent || 'its agent')
  return `A role on ${agent || 'its agent'}`
}

/**
 * Who can decide an approval step, from the catalog read: one choice per
 * agent and role, each with its label, its people and whether anyone holds it.
 * Null when the catalog does not carry `approval_roles` (the form then keeps
 * its two plain choices).
 */
export function approvalChoices(catalog) {
  const agents = catalog?.agents || []
  if (!agents.some((a) => Array.isArray(a.approval_roles))) return null
  const out = []
  for (const a of agents) {
    for (const r of a.approval_roles || []) {
      if (!r?.role) continue
      const people = Array.isArray(r.people) ? r.people : []
      out.push({
        agent: a.name,
        role: r.role,
        label: r.label || roleWords(r.role, a.name),
        people,
        filled: Boolean(r.filled) && people.length > 0,
        message: r.message || null,
      })
    }
  }
  return out
}

/** The choice an approval step stands on, or null. */
export function choiceOf(choices, step, agent) {
  return (choices || []).find((c) => c.role === step.role && c.agent === agent) || null
}

/** The agents this workflow's playbook steps use, in step order. */
export const workflowAgents = (steps) => [...new Set(steps.filter((s) => s.kind === 'playbook' && s.agent).map((s) => s.agent))]

/**
 * The filled choice an approval step at `i` starts on, among the agents this
 * workflow's steps use (the server refuses any other): on the agent of the step
 * below it, else the step above it, else the first filled one of those agents.
 * Null when none of them has anyone to decide.
 */
export function defaultDecider(choices, steps, i) {
  const used = new Set(workflowAgents(steps))
  const filled = (choices || []).filter((c) => c.filled && used.has(c.agent))
  if (!filled.length) return null
  const onAgent = (agent) => agent && filled.find((c) => c.agent === agent)
  const near = (from, by) => {
    for (let j = from; j >= 0 && j < steps.length; j += by) if (steps[j].kind === 'playbook' && steps[j].agent) return steps[j].agent
    return null
  }
  return onAgent(near(i + 1, 1)) || onAgent(near(i - 1, -1)) || filled[0]
}

/**
 * Set every approval step that has no decider, or whose decider's agent is no
 * longer one of the workflow's, on its default choice; with no default it
 * stays without one (`undecided`) until a step brings one in. A decider still
 * on a workflow agent (picked by hand or not) is never changed.
 */
export function placeDeciders(steps, catalog) {
  const choices = approvalChoices(catalog)
  if (!choices) return steps
  const used = new Set(workflowAgents(steps))
  steps.forEach((s, i) => {
    if (s.kind !== 'approval' || (s.agent && used.has(s.agent))) return
    const c = defaultDecider(choices, steps, i)
    s.role = c ? c.role : null
    s.agent = c ? c.agent : null
    s.undecided = !c
  })
  return steps
}

const orList = (xs) => (xs.length < 2 ? xs.join('') : `${xs.slice(0, -1).join(', ')} or ${xs.at(-1)}`)
export const ADD_RELEASED = 'Add the step this approval releases, then pick who decides.'

/** Why an approval step has no decider yet, in one quiet sentence; null when it has one. */
export function deciderGap(steps, i) {
  const s = steps[i]
  if (!s || s.kind !== 'approval' || !s.undecided) return null
  if (!steps.slice(i + 1).some((o) => o.kind === 'playbook' && o.agent)) return ADD_RELEASED
  const agents = workflowAgents(steps)
  return `Nobody can decide for ${orList(agents)} yet. Give a person the primary or approver seat on ${agents.length > 1 ? 'one of them' : 'it'}.`
}

/** Look a playbook up in the catalog. */
export function findPlaybook(catalog, agent, playbook) {
  const a = (catalog?.agents || []).find((x) => x.name === agent)
  return (a?.playbooks || []).find((p) => p.name === playbook) || null
}

/** Every playbook of the catalog, flat, for the add-a-step list. */
export function catalogEntries(catalog) {
  const out = []
  for (const a of catalog?.agents || []) {
    for (const p of a.playbooks || []) out.push({ agent: a.name, playbook: p })
  }
  return out
}

/** A new playbook step from a catalog pick. */
export function playbookStep(agent, p, extra = {}) {
  return {
    uid: uid(),
    key: null,
    kind: 'playbook',
    name: extra.name || words(String(p?.name || '').replace(/-/g, ' ')).replace(/^./, (c) => c.toUpperCase()),
    agent,
    playbook: p?.name || extra.playbook || null,
    script: Boolean(p?.script),
    values: [],
    instructions: '',
    irreversible: Boolean(extra.irreversible),
    whenOn: false,
    when: { step: '', field: '', equals: '' },
    note: extra.note || null,
    candidates: extra.candidates || [],
    base: null,
  }
}

/** A new "A person approves" step. */
export function approvalStep(extra = {}) {
  return {
    uid: uid(),
    key: null,
    kind: 'approval',
    name: extra.name || 'Approve',
    role: 'approver',
    agent: extra.agent || null,
    whenOn: false,
    when: { step: '', field: '', equals: '' },
    note: null,
    base: null,
  }
}

/** The results a step offers to the steps below it: declared results plus declared outputs. */
export function resultsOf(step, catalog) {
  if (!step || step.kind !== 'playbook') return []
  const names = new Map()
  const p = findPlaybook(catalog, step.agent, step.playbook)
  for (const r of p?.results || []) if (r?.name) names.set(fieldName(r.name), r.type || 'string')
  for (const [n, t] of Object.entries(step.base?.outputs || {})) if (!names.has(n)) names.set(n, t)
  return [...names].map(([name, type]) => ({ name, type }))
}

/** Unique keys, made from the names; an edited workflow keeps the keys it had. */
export function assignKeys(steps) {
  const used = new Set(steps.filter((s) => s.base?.key).map((s) => s.base.key))
  const keys = {}
  for (const s of steps) {
    if (s.base?.key) {
      keys[s.uid] = s.base.key
      continue
    }
    const root = slugify(s.name, s.kind === 'approval' ? 'approve' : 'step').slice(0, 58)
    let k = root
    for (let i = 2; used.has(k); i += 1) k = `${root}-${i}`
    used.add(k)
    keys[s.uid] = k
  }
  return keys
}

/**
 * An "Only when" value as the type of the result it reads (trinity#5252 must-fix 6). The runner
 * compares the stored JSON value with `==`, so the text "true" never equals a yes/no result and
 * "3" never equals a number: such a step was always skipped. Text that does not read as the type
 * goes as typed (the result is never that value either way).
 */
export function whenValueOf(text, type) {
  const t = String(text ?? '').trim()
  if (type === 'boolean') {
    const v = t.toLowerCase()
    if (v === 'true' || v === 'yes') return true
    if (v === 'false' || v === 'no') return false
    return text
  }
  if (type === 'number' || type === 'integer') {
    const n = t === '' ? NaN : Number(t)
    if (Number.isFinite(n) && (type === 'number' || Number.isInteger(n))) return n
    return text
  }
  return text
}

function scalarOf(v) {
  if (v.base !== undefined && String(v.base) === v.text) return v.base
  return v.text
}

/** True when every step names what it runs (an example's unresolved step, or an approval with no decider, does not). */
export function stepsComplete(steps) {
  return steps.every((s) => (s.kind === 'approval' ? !s.undecided && Boolean(s.agent || firstAgent(steps)) : Boolean(s.agent && s.playbook)))
}

const firstAgent = (steps) => steps.find((s) => s.kind === 'playbook' && s.agent)?.agent || null

/** The approval step's agent: its own, else the playbook step it releases, else the first. */
export function approverAgent(steps, i) {
  const s = steps[i]
  if (s.agent) return s.agent
  for (let j = i + 1; j < steps.length; j += 1) if (steps[j].kind === 'playbook' && steps[j].agent) return steps[j].agent
  return firstAgent(steps)
}

/**
 * The declaration the form sends. `base` is the definition the form read on an
 * edit (null on create); `limits` is sent only on create. `schedule` is the
 * block "How a run starts" sends (null: by hand, and a saved one is dropped);
 * left undefined, a saved block travels back untouched.
 */
export function toDefinition({ name, steps, catalog, base = null, limits = null, schedule = undefined, starters = undefined }) {
  const keys = assignKeys(steps)
  const byUid = Object.fromEntries(steps.map((s) => [s.uid, s]))
  // Outputs the steps below need: a value taken from a step, or an "Only when" field.
  const needs = {}
  const need = (stepUid, field) => {
    const src = byUid[stepUid]
    if (!src || !field) return
    const type = resultsOf(src, catalog).find((r) => r.name === field)?.type || 'string'
    ;(needs[stepUid] ||= {})[field] = type
  }
  for (const s of steps) {
    for (const v of s.values || []) if (v.mode === 'from' && v.from?.step) need(v.from.step, v.from.field)
    if (s.whenOn && s.when?.step) need(s.when.step, s.when.field)
  }

  const stations = steps.map((s, i) => {
    const after = i ? [keys[steps[i - 1].uid]] : []
    const st = s.base ? { ...s.base } : {}
    st.key = keys[s.uid]
    // A saved step with no declared name keeps it absent while the shown name is unchanged.
    if (!(s.base && s.base.name === undefined && s.name === s.shownName)) st.name = String(s.name || '').trim()
    st.after = after
    if (s.whenOn && s.when?.field) {
      const typeOf = resultsOf(byUid[s.when.step], catalog).find((r) => r.name === s.when.field)?.type || 'string'
      const eq = s.when.base !== undefined && String(s.when.base) === String(s.when.equals)
        ? s.when.base
        : whenValueOf(s.when.equals, typeOf)
      st.when = { field: s.when.field, equals: eq }
    } else if (s.base) st.when = null
    else delete st.when
    if (s.kind === 'approval') {
      // An approval step runs nothing: the declaration takes only these keys on
      // it, and refuses a playbook; a top-level agent is accepted only when it equals
      // the approver's agent (the read carries agent).
      const agent = approverAgent(steps, i)
      st.kind = 'approval'
      st.approver = { role: s.role, agent }
      for (const k of Object.keys(st)) if (!APPROVAL_KEYS.has(k)) delete st[k]
      return st
    }
    st.agent = s.agent
    st.playbook = s.playbook
    if (s.irreversible) st.irreversible = true
    else delete st.irreversible
    const text = String(s.instructions || '').trim()
    if (text && !s.script) st.instructions = text
    else delete st.instructions
    const w = { ...(s.extraWith || {}) }
    for (const v of s.values || []) {
      const n = fieldName(v.name)
      if (!n) continue
      if (v.mode === 'from') {
        if (v.from?.step && v.from?.field) w[n] = { from: { step: keys[v.from.step], field: v.from.field } }
      } else if (v.mode === 'start') {
        if (v.spec) w[n] = v.spec
      } else if (String(v.text ?? '') !== '') {
        w[n] = { value: scalarOf(v) }
      }
    }
    if (Object.keys(w).length) st.with = w
    else delete st.with
    const add = needs[s.uid]
    if (add) {
      const outputs = { ...(st.outputs || {}) }
      let changed = false
      for (const [f, t] of Object.entries(add)) if (!(f in outputs)) { outputs[f] = t; changed = true }
      if (changed || st.outputs) st.outputs = Object.fromEntries(Object.entries(outputs).sort())
    }
    return st
  })

  const body = { slug: base?.slug || slugify(name, ''), name: String(name || '').trim(), stations }
  if (base) {
    for (const k of Object.keys(base)) if (!(k in body)) body[k] = base[k]
  } else if (limits) body.limits = limits
  if (schedule) body.schedule = schedule
  else if (schedule === null) delete body.schedule
  // Who can start a run: the agents named (workflowStarters.startersBlock); null names none.
  if (starters) body.starters = starters
  else if (starters === null) delete body.starters
  return body
}

/** The form's steps from a saved definition (an edit). */
export function fromDefinition(def, catalog) {
  const stations = Array.isArray(def?.stations) ? def.stations : []
  const uids = Object.fromEntries(stations.map((st) => [st.key, uid()]))
  return stations.map((st) => {
    const whenFrom = (() => {
      if (!st.when) return { step: '', field: '', equals: '' }
      const src = stations.find((o) => o.key !== st.key && Object.prototype.hasOwnProperty.call(o.outputs || {}, st.when.field))
      return { step: src ? uids[src.key] : '', field: st.when.field, equals: String(st.when.equals ?? ''), base: st.when.equals }
    })()
    const shown = st.name || st.key.replace(/-/g, ' ').replace(/^./, (c) => c.toUpperCase())
    const common = {
      uid: uids[st.key],
      key: st.key,
      name: shown,
      shownName: shown,
      whenOn: Boolean(st.when),
      when: whenFrom,
      note: null,
      base: st,
    }
    if (st.kind === 'approval') {
      return { ...common, kind: 'approval', role: st.approver?.role || 'approver', agent: st.approver?.agent || st.agent }
    }
    const p = findPlaybook(catalog, st.agent, st.playbook)
    const values = []
    const extraWith = {}
    for (const [n, spec] of Object.entries(st.with || {})) {
      if ('value' in spec) values.push({ name: n, mode: 'text', text: String(spec.value ?? ''), base: spec.value })
      else if (spec && 'start' in spec) values.push({ name: n, mode: 'start', text: '', spec })
      else if (spec.from) values.push({ name: n, mode: 'from', text: '', from: { step: uids[spec.from.step], field: spec.from.field } })
      else extraWith[n] = spec
    }
    return {
      ...common,
      kind: 'playbook',
      agent: st.agent,
      playbook: st.playbook,
      script: Boolean(p?.script),
      values,
      extraWith,
      instructions: st.instructions || '',
      irreversible: Boolean(st.irreversible),
      candidates: [],
    }
  })
}

/** The form's steps from a catalog example. */
export function fromExample(example, catalog) {
  return (example?.steps || []).map((s) => {
    if (s.kind === 'approval' || s.resolved === 'person') return approvalStep({ name: s.name })
    const agent = s.resolved === 'prefilled' ? s.agent : null
    const p = agent ? findPlaybook(catalog, agent, s.playbook) : null
    return playbookStep(agent, p || { name: s.playbook }, {
      name: s.name,
      playbook: s.playbook,
      irreversible: s.irreversible,
      note: s.resolved === 'prefilled' ? null : s.message,
      candidates: s.candidates || [],
    })
  })
}

/** A refusal in the plan's plain words, or null when the form has no words for it. */
export function plainRefusal(r, step) {
  const agent = r.agent || step?.agent || 'the agent'
  switch (r.code) {
    case 'playbook_not_found':
      return `${agent} no longer has this playbook. Pick another.`
    case 'playbook_gated':
      return "Needs a person's approval each time; a workflow cannot run it yet."
    case 'agent_not_running':
      return `Start ${agent}, then save again.`
    case 'approval_role_unassigned':
      return `Nobody approves for ${agent} yet. Choose someone else, or give a person the approver seat on ${agent}.`
    case 'approval_agent_undeclared':
      return 'Pick someone who decides for an agent this workflow uses.'
    case 'station_approver_unreachable':
      return `Nobody who can agree for ${agent} can be asked.`
    case 'irreversible_without_approval':
      return "Add 'A person approves' above this step."
    case 'instructions_on_script':
      return 'This playbook is a script; it takes values only.'
    case 'with_from_unknown':
      return 'A value comes from a step that is not above this one. Pick it again.'
    case 'with_value_credential':
      return 'A value looks like a credential; a workflow never carries one.'
    case 'instructions_too_long':
      return 'Instructions are at most 1,200 characters.'
    case 'invalid_step_name':
      return 'A step name is 1 to 80 characters.'
    default:
      return null
  }
}

/** True when the server's text reads as a sentence, not a code. */
export const readsAsSentence = (t) => /\s/.test(String(t || '').trim()) && !String(t).includes('_')
export const CANT_SAVE = "This step can't be saved yet."

/**
 * A refusal's words: the server's sentence when it reads as one, else the
 * plain fallback with the server's text kept as a `title`. Never a code.
 */
export function refusalWords(message, opts = {}) {
  const raw = String(message || '')
  if (!readsAsSentence(refusalText(raw))) return { text: CANT_SAVE, title: raw }
  return { text: refusalText(raw, opts), title: '' }
}

/** A step marked "Cannot be undone" with no approval step directly above it. */
export function needsApprovalAbove(steps, i) {
  const s = steps[i]
  return Boolean(s && s.kind === 'playbook' && s.irreversible && !(i > 0 && steps[i - 1].kind === 'approval'))
}

/**
 * Where a refusal is shown: 'name', 'limits', a step uid, or 'top'. A refusal
 * that names a step on the form is shown beside it, words or not.
 */
export function placeOf(r, keyToUid) {
  if (STARTER_CODES.includes(r.code)) return 'starters'
  if (['invalid_name', 'invalid_slug', 'slug_taken', 'slug_mismatch'].includes(r.code)) return 'name'
  if (String(r.code || '').startsWith('limit')) return 'limits'
  if (r.step && keyToUid[r.step]) return keyToUid[r.step]
  return 'top'
}

const STATION_PREFIX = /^\s*Station\s+([^\s:]+):\s*/
const capital = (t) => t.replace(/^./, (c) => c.toUpperCase())

/**
 * The server's sentence without its "Station <key>:" lead. `steps` (in order)
 * and `keys` (uid → key) let a sentence shown away from its step lead with the
 * step's number and name instead; the key itself is never shown.
 */
export function refusalText(message, { steps = null, keys = null } = {}) {
  const text = String(message || '')
  const m = text.match(STATION_PREFIX)
  if (!m) return text
  const rest = text.slice(m[0].length)
  if (steps && keys) {
    let i = steps.findIndex((s) => keys[s.uid] === m[1])
    // "Station 3:" — a station the server could only number.
    if (i < 0 && /^\d+$/.test(m[1]) && Number(m[1]) <= steps.length) i = Number(m[1]) - 1
    if (i >= 0) return `Step ${i + 1}, ${String(steps[i].name || '').trim() || 'unnamed'}: ${rest}`
  }
  return capital(rest)
}
