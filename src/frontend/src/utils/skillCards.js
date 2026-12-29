/**
 * The agent Skills tab's rules (trinity-enterprise#754), as a pure module.
 *
 * One tab replaced two (Playbooks + the library-only Skills tab): **Own
 * skills**, from the agent's `.claude/skills/` (live, or its last-known list
 * when stopped), and **Shared skills**, the platform's library assignments.
 * Every decision lives here so it is executed by tests without a mount
 * (`skillCards.spec.js`); `components/skills/SkillsTab.vue` only renders it.
 *
 * - Every skill renders in exactly ONE section. A #2914 name conflict renders
 *   in both, as it always has: the agent's own copy is what runs, and the
 *   library assignment is still there to unassign.
 * - Run needs the agent running, the skill present in the LIVE list (a
 *   last-known list never drives Run) and `user_invocable`.
 * - The gate line is shown to everyone and names an approver KIND, never a
 *   person — the gate map is readable by every viewer and by agent keys.
 * - Approval controls go to the owner or an admin, never on an ephemeral or
 *   the system agent (ent#753 refuses gates on ghosts; the system agent keeps
 *   today's no-management rule).
 * - Nothing is inferred from a read that has not answered: with the
 *   assignments unknown no own skill is called "left over from the library",
 *   and with the gate map unknown no approval toggle can be flipped.
 */
import { DEPRECATED_TITLE } from '../components/skills/contract'
import { isDeprecationCode } from './skillDelivery'
import { describeSkill } from './skillDescription'

// The backend's `skill_packaging.SKILL_NAME_RE`: what a gate can be keyed on.
export const SKILL_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/

/**
 * The author's `automation:` frontmatter, relabelled by meaning (Q4): it is a
 * declaration of how the skill behaves INSIDE its own run, which nothing
 * enforces — "approval" and "gated" belong to the enforced gate only.
 */
export const MODE_CHIPS = Object.freeze({
  autonomous: { label: 'runs unattended', variant: 'autonomous', icon: 'loop' },
  gated: { label: 'asks mid-run', variant: 'info', icon: 'pause' },
  manual: { label: 'start by hand', variant: 'neutral', icon: 'person' },
})

export function modeChip(automation) {
  if (typeof automation !== 'string' || !automation.trim()) return null
  const value = automation.trim()
  const known = MODE_CHIPS[value.toLowerCase()]
  return { ...(known || { label: value, variant: 'neutral', icon: null }), title: `automation: ${value}` }
}

const KIND_LABELS = Object.freeze({ primary: 'the primary contact', approver: 'an approver' })
const KIND_OPTION_LABELS = Object.freeze({ primary: 'Primary contact', approver: 'Approver' })

/** A canon role (`role:<id>`, trinity-enterprise#848) as a person reads it —
 *  "Head of sales" — the backend's `role_addressing.role_label`, for a value
 *  the API sent no label for. Null for anything else. */
export function roleLabel(value) {
  if (typeof value !== 'string' || !value.startsWith('role:')) return null
  const text = value.slice(5).toLowerCase().split(/[._-]+/).filter(Boolean).join(' ')
  return text ? text[0].toUpperCase() + text.slice(1) : null
}

/** An approver as a sentence reads it. Never a person. One chain with the
 *  picker's: a kind's own name, else the API's `label` (a role's), else the
 *  humanised role id. A kind first: the API labels a kind with its bare value. */
export function kindLabel(kind, label) {
  return KIND_LABELS[kind] || label || roleLabel(kind) || kind
}

/** An approver as the picker lists it. */
export function kindOptionLabel(kind, label) {
  return KIND_OPTION_LABELS[kind] || label || roleLabel(kind) || kind
}

const low = (s) => (typeof s === 'string' ? s.trim().toLowerCase() : '')

/** The directory of a listed skill: the agent server's `dir`, or (an image
 *  from before ent#754) the segment of `path` that holds SKILL.md. */
export function skillDir(skill) {
  if (skill && typeof skill.dir === 'string' && skill.dir) return skill.dir
  const parts = String(skill?.path || '').split('/')
  const at = parts.lastIndexOf('SKILL.md')
  return at > 0 ? parts[at - 1] : ''
}

/** The key a NEW gate on this skill is written under: the name when it can
 *  carry one (what a request types, so the request-time check sees it), else
 *  the directory, lower-cased (the backend lower-cases too). A gate that
 *  already exists is always written under its own key — see `gateKey` below. */
export function gateKeyFor({ name, dir }) {
  if (typeof name === 'string' && SKILL_NAME_RE.test(name)) return name.toLowerCase()
  if (typeof dir === 'string' && SKILL_NAME_RE.test(dir)) return dir.toLowerCase()
  return null
}

/** #183 delivery statuses, as the shared card's badge says them. A partial
 *  delivery is never a green tick. */
const INJECTION_BADGES = Object.freeze({
  injected: { label: 'synced', variant: 'success' },
  unchanged: { label: 'up to date', variant: 'neutral' },
  fallback: { label: 'partial', variant: 'warning' },
  failed: { label: 'failed', variant: 'danger' },
})

/** A named delivery warning, said for this agent. */
export function warningText(w) {
  const [kind, detail] = String(w).split(':')
  if (kind === 'missing_binary') return `${detail} is not installed in this agent — the skill may not run`
  if (kind === 'missing_env') return `${detail} is not set in this agent's environment`
  if (kind === 'multi_file_dropped_old_image') {
    return 'Only SKILL.md was copied — the agent image predates multi-file skills. Rebuild the base image for the full package.'
  }
  return String(w)
}

/** The last sync's warnings minus the deprecation code (ent#672): the badge
 *  already says a skill is retired; this list is for what went wrong. */
export function runWarnings(result) {
  return (result?.warnings || []).filter((w) => !isDeprecationCode(w))
}

function runVerdict({ running, inLive, liveState, userInvocable, ownCopyRuns, gated }) {
  if (!running) return { enabled: false, title: 'Start the agent to run' }
  if (liveState !== 'live') return { enabled: false, title: "The agent isn't answering right now" }
  if (ownCopyRuns) {
    return { enabled: false, title: "The agent's own skill of this name runs: use it from Own skills" }
  }
  if (!inLive) return { enabled: false, title: 'Not in the agent yet: sync now, or start it again' }
  if (!userInvocable) return { enabled: false, title: 'This skill is not user-invocable' }
  if (gated) return { enabled: true, title: 'Asks the approver first: nothing runs until they say yes' }
  return { enabled: true, title: 'Run now' }
}

function gateLineFor({ gate, kinds, recommended, showApproval }) {
  if (gate) {
    const kind = kinds.get(gate.approver)
    if (kind?.viewer_fills) return { tone: 'locked', text: 'Needs approval: you approve this' }
    // No approvers row for the kind (an older backend, or a kind this install
    // no longer offers): the gate entry's own `approver_reachable` decides.
    const reachable = kind ? kind.reachable : gate.approver_reachable !== false
    const who = kindLabel(gate.approver, kind?.label)
    if (!reachable) {
      // trinity-enterprise#881: filled, but its people can't open the agent —
      // the remedy is a share, not an assignment.
      const why = kind ? kind.unreachable : gate.approver_unreachable
      if (why === 'not_shared') {
        return { tone: 'warn', text: `Needs approval from ${who}: not shared with them` }
      }
      return { tone: 'warn', text: `Needs approval from ${who}: nobody fills it yet` }
    }
    // trinity-enterprise#1630: who stands in while nobody holds the primary seat.
    const standIn = { owner: "the agent's owner", approver: 'an approver' }[kind?.stood_in]
    if (standIn) return { tone: 'locked', text: `Needs approval from ${standIn}: no primary yet` }
    return { tone: 'locked', text: `Needs approval from ${who}` }
  }
  if (recommended && showApproval) return { tone: 'warn', text: 'Author recommends approval: not gated' }
  return null
}

/**
 * Build both sections' cards and the gates that match no card.
 *
 * @returns {{own: object[], shared: object[], unmatchedGates: object[]}}
 */
/**
 * #1512 — the `script:` file a playbook declares, from the agent's live
 * listing, or null. A declared script runs with no model; this is the one
 * mark the list shows for it (the backend decides, the mark only tells).
 */
export function scriptOf(entry) {
  const v = entry?.script
  return typeof v === 'string' && v.trim() ? v.trim() : null
}

function scriptBadge(name, file) {
  return { label: 'script', variant: 'info',
    title: `Runs ${file} directly, with no model (capped at 120 s)`, testid: `skill-script-${name}` }
}

/**
 * trinity-enterprise#1382 — why this agent's runtime refuses a run of a skill,
 * said before anyone runs it. The agent server sets `run_refusal` on OpenCode
 * only (`shell_line`: OpenCode runs a shell line before the model starts, with
 * no guardrail check). Run stays offered: the refusal at run time is the
 * authority, and it names the same fix.
 */
export const RUN_REFUSALS = Object.freeze({
  shell_line: {
    label: "won't run on OpenCode",
    title: 'This skill has a shell line (!`…`), which OpenCode would run before the model starts, '
      + 'with no guardrail check, so running it on this agent is refused. If the text is an example, '
      + 'write it with a space (! `cmd`); otherwise have the skill tell the agent to run the command '
      + 'with its shell tool.',
  },
})

/** The refusal code a listed skill carries, when this tab knows it, else null. */
export function runRefusalOf(entry) {
  const code = entry?.run_refusal
  return typeof code === 'string' && RUN_REFUSALS[code] ? code : null
}

function runRefusalBadge(name, code) {
  return { label: RUN_REFUSALS[code].label, variant: 'warning', dot: true,
    title: RUN_REFUSALS[code].title, testid: `skill-run-refusal-${name}` }
}

export function buildSkillCards({
  agentList = [], agentListState = 'idle', running = false,
  assigned = [], library = [], conflictNames = new Set(), injectionResults = {},
  gates = [], approvers = [],
  canManage = false, isSystem = false, isEphemeral = false,
  assignmentsKnown = true, gatesKnown = true,
} = {}) {
  const showApproval = Boolean(canManage) && !isSystem && !isEphemeral
  const showManage = Boolean(canManage) && !isSystem
  const kinds = new Map(approvers.map((a) => [a.kind, a]))
  const gateByKey = new Map(gates.map((g) => [low(g.skill_name), g]))
  const libByName = new Map(library.map((s) => [low(s.name), s]))
  const conflicts = new Set([...conflictNames].map(low))
  const assignedByName = new Map(assigned.map((r) => [low(r.skill_name), r]))
  const liveState = agentListState
  const listKnown = liveState === 'live' || liveState === 'last_known'

  const liveByKey = new Map()
  for (const s of agentList) {
    for (const k of [low(s.name), low(skillDir(s))]) if (k && !liveByKey.has(k)) liveByKey.set(k, s)
  }
  const matched = new Set()
  const findGate = (...keys) => {
    for (const k of keys.map(low)) {
      if (k && gateByKey.has(k)) { matched.add(k); return gateByKey.get(k) }
    }
    return null
  }

  // ---- Shared: one card per platform assignment --------------------------
  const shared = assigned.map((r) => {
    const name = r.skill_name
    const key = low(name)
    const entry = libByName.get(key) || null
    const liveEntry = liveByKey.get(key) || null
    const conflict = conflicts.has(key) || r.delivery_status === 'conflict'
    const ownCopyRuns = conflict || liveEntry?.source === 'agent'
    const result = injectionResults?.[name] || null
    const warnings = runWarnings(result)
    const viaSets = r.via_sets || []
    const setOnly = r.individual === false
    const gate = findGate(name, liveEntry ? skillDir(liveEntry) : '')
    const userInvocable = (liveEntry?.user_invocable ?? entry?.user_invocable) !== false
    const recommended = entry?.approval === 'recommended' || liveEntry?.approval === 'recommended'
    // Only the copy that runs: with the agent's own copy running, its Own card says it.
    const runRefusal = ownCopyRuns ? null : runRefusalOf(liveEntry)

    const badges = []
    if (runRefusal) badges.push(runRefusalBadge(name, runRefusal))
    if (entry?.deprecated) {
      badges.push({ label: 'deprecated', variant: 'warning', title: DEPRECATED_TITLE, testid: `skill-deprecated-assigned-${name}` })
    }
    if (conflict) badges.push({ label: 'name conflict', variant: 'warning', dot: true, testid: `skill-conflict-${name}` })
    else if (result && INJECTION_BADGES[result.status]) badges.push({ ...INJECTION_BADGES[result.status] })
    if (!userInvocable) badges.push({ label: 'not user-invocable', variant: 'neutral' })
    if (liveEntry && scriptOf(liveEntry)) badges.push(scriptBadge(name, scriptOf(liveEntry)))
    // Last: the one badge that can grow long (whole on hover), so it never
    // pushes a fact to act on out of the fixed badge area.
    if (viaSets.length) {
      badges.push({ label: `via ${viaSets.join(', ')}`, variant: 'purple', title: `Assigned via ${viaSets.join(', ')}`,
        testid: `skill-via-${name}` })
    }

    let note = null
    if (conflict) {
      note = { text: "The agent's own skill runs; this library copy was not installed", tone: 'warning',
        detail: true, testid: 'skill-conflict-note' }
    } else if (result?.error) {
      note = { text: result.error, tone: 'danger', detail: true }
    } else if (warnings.length === 1) {
      note = { text: warningText(warnings[0]), tone: 'warning', detail: true }
    } else if (warnings.length > 1) {
      note = { text: `${warnings.length} delivery warnings`, tone: 'warning', detail: true }
    } else if (entry?.deprecated && entry?.superseded_by) {
      note = { text: `Superseded by ${entry.superseded_by}`, tone: 'warning', detail: true,
        testid: `skill-superseded-assigned-${name}` }
    } else if (!entry) {
      note = { text: 'No longer in the library', tone: 'muted' }
    } else if (running && liveState === 'live' && !liveEntry) {
      note = { text: 'Not in the agent yet: sync now, or start it again', tone: 'muted' }
    }

    return {
      id: `shared:${name}`, section: 'shared', name, dir: liveEntry ? skillDir(liveEntry) : name,
      description: entry?.description ?? liveEntry?.description ?? null,
      argumentHint: liveEntry?.argument_hint ?? null,
      version: entry?.version || null,
      mode: modeChip(entry?.automation ?? liveEntry?.automation),
      badges, note, conflict, setOnly, viaSets, warnings, injection: result, runRefusal,
      deprecated: Boolean(entry?.deprecated), supersededBy: entry?.superseded_by || null,
      orphan: !entry,
      // An existing gate is changed or cleared under the key it is stored on
      // (it may be the directory, matched above); only a new one takes the name.
      gateKey: gate ? low(gate.skill_name) : gateKeyFor({ name, dir: liveEntry ? skillDir(liveEntry) : name }),
      gate, gateLine: gateLineFor({ gate, kinds, recommended, showApproval }),
      run: runVerdict({ running, inLive: Boolean(liveEntry), liveState, userInvocable, ownCopyRuns, gated: Boolean(gate) }),
      canEditRun: userInvocable,
      controls: {
        approval: showApproval,
        toggleDisabled: null,
        unassign: {
          show: showManage,
          disabled: setOnly,
          title: setOnly ? `Assigned via ${viaSets.join(', ')}: unassign the set to remove it` : 'Unassign from this agent',
        },
        clear: false,
      },
    }
  })
  for (const c of shared) {
    if (c.controls.approval && !gatesKnown) c.controls.toggleDisabled = gatesUnread
    else if (!c.gateKey && c.controls.approval) c.controls.toggleDisabled = cantCarry
  }

  // ---- Own: everything the agent has that Shared does not render ---------
  const own = []
  for (const s of agentList) {
    const k = low(s.name)
    const d = low(skillDir(s))
    const isAssigned = assignedByName.has(k) || (d && assignedByName.has(d))
    const ownCopy = conflicts.has(k) || (d && conflicts.has(d)) || s.source === 'agent'
    if (isAssigned && !ownCopy) continue
    const leftover = assignmentsKnown && s.source === 'platform' && !isAssigned
    const gate = findGate(s.name, skillDir(s))
    const userInvocable = s.user_invocable !== false
    const runRefusal = runRefusalOf(s)
    const badges = []
    // First after the mode chip: the own card has one badge line, and this is the fact to act on.
    if (runRefusal) badges.push(runRefusalBadge(s.name, runRefusal))
    if (leftover) {
      badges.push({ label: 'from library', variant: 'neutral',
        title: 'Delivered by the library but no longer assigned; the next sync removes it' })
    }
    if (!userInvocable) badges.push({ label: 'not user-invocable', variant: 'neutral' })
    if (scriptOf(s)) badges.push(scriptBadge(s.name, scriptOf(s)))
    const gateKey = gate ? low(gate.skill_name) : gateKeyFor({ name: s.name, dir: skillDir(s) })
    own.push({
      id: `own:${s.name}`, section: 'own', name: s.name, dir: skillDir(s),
      description: s.description ?? null, argumentHint: s.argument_hint ?? null,
      mode: modeChip(s.automation), badges, note: null, leftover, runRefusal,
      gateKey, gate, gateLine: gateLineFor({ gate, kinds, recommended: s.approval === 'recommended', showApproval }),
      run: runVerdict({ running, inLive: true, liveState, userInvocable, ownCopyRuns: false, gated: Boolean(gate) }),
      canEditRun: userInvocable,
      controls: {
        approval: showApproval,
        toggleDisabled: !showApproval ? null : !gatesKnown ? gatesUnread : !gateKey ? cantCarry : null,
        unassign: { show: false, disabled: true, title: '' },
        clear: false,
      },
    })
  }

  // ---- Gates that match no card (ent#753: sticky until cleared) ----------
  const unmatchedGates = !listKnown ? [] : gates
    .filter((g) => !matched.has(low(g.skill_name)))
    .map((g) => ({
      id: `gate:${g.skill_name}`, section: 'own', name: g.skill_name, missing: true, gate: g,
      gateLine: { tone: 'warn', text: "Not in this agent's skills list: gate kept" },
      controls: { approval: false, toggleDisabled: null, unassign: { show: false, disabled: true, title: '' },
        clear: showManage },
    }))

  return { own, shared, unmatchedGates }
}

const cantCarry = "This skill's name can't carry a gate: use letters, digits, dots, dashes or underscores (up to 64)"
const gatesUnread = "The approval settings couldn't be read: retry above"

// trinity-enterprise#584 — the card's description slot, as segments so the
// field name renders as code. A skill without a description tells its author
// where to write one (the Skills tab is the author-facing surface); the hover
// names the file. A gate that matches no skill keeps its own line.
const AUTHOR_HINT = [{ text: 'No description yet. Add ' }, { code: 'description:' }, { text: ' to its SKILL.md.' }]

export function descriptionLine(card) {
  if (card?.missing) {
    return { muted: true, segments: [{ text: 'This gate stays until someone clears it.' }], title: undefined }
  }
  const d = describeSkill(card?.description)
  if (!d.missing) return { muted: false, segments: [{ text: d.text }], title: d.text }
  const title = card?.section === 'shared'
    ? "Add a description: line to this skill's SKILL.md in the skills library"
    : `Add a description: line to the frontmatter of .claude/skills/${card?.dir || card?.name}/SKILL.md`
  return { muted: true, segments: AUTHOR_HINT, title }
}
