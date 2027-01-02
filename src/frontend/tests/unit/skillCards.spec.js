/**
 * trinity-enterprise#754 — the Skills tab's rules, as a pure module.
 *
 * Every decision the merged tab makes lives in `utils/skillCards.js` so it can
 * be executed here without a mount: which section a skill lands in (exactly
 * one, a #2914 conflict in both), whether Run is offered, what the gate line
 * says, who sees the approval controls, and the author's mode chip. The tab
 * component only renders what this returns (its wiring is mounted in
 * skillsTab.mount.spec.js).
 */
import { describe, it, expect } from 'vitest'
import {
  buildSkillCards, gateKeyFor, modeChip, kindLabel, kindOptionLabel, SKILL_NAME_RE, RUN_REFUSALS, runRefusalOf,
} from '../../src/utils/skillCards'

const live = (name, over = {}) => ({
  name, description: `${name} does things`, path: `.claude/skills/${name}/SKILL.md`,
  user_invocable: true, automation: null, argument_hint: null,
  source: 'agent', dir: name, approval: null, ...over,
})
const row = (skill_name, over = {}) => ({ skill_name, individual: true, via_sets: [], delivery_status: null, ...over })
const lib = (name, over = {}) => ({ name, description: `${name} from the library`, automation: null,
  user_invocable: true, deprecated: false, superseded_by: null, approval: null, version: 'abcdef123456', ...over })
const gate = (skill_name, over = {}) => ({ skill_name, approver: 'primary', approver_reachable: true, origin: 'set', ...over })
const PRIMARY_ME = [{ kind: 'primary', reachable: true, viewer_fills: true }]
const PRIMARY_OTHER = [{ kind: 'primary', reachable: true, viewer_fills: false }]

function cards(over = {}) {
  return buildSkillCards({
    agentList: [], agentListState: 'live', running: true,
    assigned: [], library: [], conflictNames: new Set(), injectionResults: {},
    gates: [], approvers: PRIMARY_OTHER,
    canManage: true, isSystem: false, isEphemeral: false,
    ...over,
  })
}
const names = (list) => list.map((c) => c.name)

describe('sections — every skill in exactly one, a conflict in both', () => {
  it('an own skill is Own, a library skill the platform delivered is Shared only', () => {
    const r = cards({
      agentList: [live('mine'), live('from-lib', { source: 'platform' })],
      assigned: [row('from-lib')], library: [lib('from-lib')],
    })
    expect(names(r.own)).toEqual(['mine'])
    expect(names(r.shared)).toEqual(['from-lib'])
  })

  it('a #2914 name conflict shows in both: the agent\'s own copy is what runs', () => {
    const r = cards({
      agentList: [live('dup')], assigned: [row('dup', { delivery_status: 'conflict' })],
      library: [lib('dup')], conflictNames: new Set(['dup']),
    })
    expect(names(r.own)).toEqual(['dup'])
    expect(names(r.shared)).toEqual(['dup'])
    expect(r.shared[0].conflict).toBe(true)
  })

  it('an assigned name whose live copy carries no marker is the agent\'s own copy too', () => {
    const r = cards({ agentList: [live('dup', { source: 'agent' })], assigned: [row('dup')], library: [lib('dup')] })
    expect(names(r.own)).toEqual(['dup'])
    expect(r.shared[0].run.enabled).toBe(false)
  })

  it('a marked directory that is no longer assigned is Own, labelled as left from the library', () => {
    const r = cards({ agentList: [live('leftover', { source: 'platform' })] })
    expect(names(r.own)).toEqual(['leftover'])
    expect(r.own[0].badges.map((b) => b.label)).toContain('from library')
  })

  it('with the assignments not known yet, nothing is called left over', () => {
    const r = cards({ agentList: [live('maybe-assigned', { source: 'platform' })], assignmentsKnown: false })
    expect(r.own[0].leftover).toBe(false)
    expect(r.own[0].badges.map((b) => b.label)).not.toContain('from library')
  })

  it('an old agent image (no source field) falls back to the assigned names', () => {
    const old = (n) => { const s = live(n); delete s.source; delete s.dir; return s }
    const r = cards({ agentList: [old('mine'), old('from-lib')], assigned: [row('from-lib')], library: [lib('from-lib')] })
    expect(names(r.own)).toEqual(['mine'])
    expect(names(r.shared)).toEqual(['from-lib'])
  })

  it('an assigned skill missing from the library still renders, as no longer in the library', () => {
    const r = cards({ assigned: [row('orphan')] })
    expect(names(r.shared)).toEqual(['orphan'])
    expect(r.shared[0].note.text).toMatch(/no longer in the library/i)
  })

  it('matching is case-insensitive and also by directory', () => {
    const r = cards({ agentList: [live('Weekly Report', { dir: 'weekly-report', source: 'platform' })],
      assigned: [row('weekly-report')], library: [lib('weekly-report')] })
    expect(r.own).toEqual([])
    expect(r.shared[0].run.enabled).toBe(true)
  })
})

describe('Run', () => {
  it('needs the agent running, the skill in the LIVE list and user-invocable', () => {
    expect(cards({ agentList: [live('a')] }).own[0].run.enabled).toBe(true)
    expect(cards({ agentList: [live('a')], running: false }).own[0].run).toEqual(
      { enabled: false, title: 'Start the agent to run' })
    expect(cards({ agentList: [live('a', { user_invocable: false })] }).own[0].run.enabled).toBe(false)
  })

  it('a last-known list never drives Run', () => {
    const r = cards({ agentList: [live('a')], agentListState: 'last_known', running: true })
    expect(r.own[0].run.enabled).toBe(false)
  })

  it('a shared skill not yet in the agent says so instead of running', () => {
    const r = cards({ assigned: [row('later')], library: [lib('later')] })
    expect(r.shared[0].run.enabled).toBe(false)
    expect(r.shared[0].note.text).toMatch(/not in the agent yet/i)
  })

  it('a gated skill still runs (it raises the approval) and says it will ask', () => {
    const r = cards({ agentList: [live('pay')], gates: [gate('pay')] })
    expect(r.own[0].run.enabled).toBe(true)
    expect(r.own[0].run.title).toMatch(/approver/i)
  })
})

describe('canon role labels (trinity-enterprise#848)', () => {
  it('one chain for the picker and the sentence: the kind, else the API label, else the humanised id', () => {
    expect(kindOptionLabel('primary', 'primary')).toBe('Primary contact')   // the API labels a kind with its value
    expect(kindLabel('approver', 'approver')).toBe('an approver')
    expect(kindOptionLabel('role:head-of-sales', 'Head of Sales EMEA')).toBe('Head of Sales EMEA')
    expect(kindOptionLabel('role:head-of-sales')).toBe('Head of sales')
    expect(kindOptionLabel('role:CFO.eu_2')).toBe('Cfo eu 2')
    expect(kindOptionLabel('primary')).toBe('Primary contact')
    expect(kindLabel('role:finance', 'Finance')).toBe('Finance')
    expect(kindLabel('role:finance')).toBe('Finance')
    expect(kindLabel('approver')).toBe('an approver')
    expect(kindLabel('something-else')).toBe('something-else')
  })

  it('a role-gated skill names the role, never its stored value', () => {
    const approvers = [...PRIMARY_OTHER, { kind: 'role:finance', reachable: true, viewer_fills: false,
      label: 'Finance team', role_id: 'finance' }]
    const r = cards({ agentList: [live('pay')], gates: [gate('pay', { approver: 'role:finance' })], approvers })
    expect(r.own[0].gateLine).toEqual({ tone: 'locked', text: 'Needs approval from Finance team' })
    const nobody = cards({ agentList: [live('pay')], approvers: PRIMARY_OTHER,
      gates: [gate('pay', { approver: 'role:head-of-sales', approver_reachable: false })] })
    expect(nobody.own[0].gateLine).toEqual({ tone: 'warn', text: 'Needs approval from Head of sales: nobody fills it yet' })
  })
})

describe('gate line — everyone sees it, it names a kind, never a person', () => {
  it('a gated skill says who approves', () => {
    const r = cards({ agentList: [live('pay')], gates: [gate('pay')] })
    expect(r.own[0].gateLine).toEqual({ tone: 'locked', text: 'Needs approval from the primary contact' })
  })

  it('"you approve this" when the viewer fills the kind', () => {
    const r = cards({ agentList: [live('pay')], gates: [gate('pay')], approvers: PRIMARY_ME, canManage: false })
    expect(r.own[0].gateLine).toEqual({ tone: 'locked', text: 'Needs approval: you approve this' })
  })

  // trinity-enterprise#881: filled, but its people can't open the agent — the
  // remedy is a share, not an assignment.
  it('an approver whose people cannot open the agent says to share it', () => {
    const r = cards({ agentList: [live('pay')], gates: [gate('pay')],
      approvers: [{ kind: 'primary', reachable: false, viewer_fills: false, unreachable: 'not_shared' }] })
    expect(r.own[0].gateLine).toEqual({ tone: 'warn',
      text: 'Needs approval from the primary contact: not shared with them' })
    const fromGate = cards({ agentList: [live('pay')], approvers: PRIMARY_OTHER,
      gates: [gate('pay', { approver: 'role:head-of-sales', approver_reachable: false,
        approver_unreachable: 'not_shared' })] })
    expect(fromGate.own[0].gateLine.text).toMatch(/: not shared with them$/)
  })

  it.each([['owner', "the agent's owner"], ['approver', 'an approver']])(
    'trinity-enterprise#1630: names who stands in for an empty primary seat (%s)', (stood_in, who) => {
      const r = cards({ agentList: [live('pay')], gates: [gate('pay')],
        approvers: [{ kind: 'primary', reachable: true, viewer_fills: false, stood_in }] })
      expect(r.own[0].gateLine).toEqual({ tone: 'locked', text: `Needs approval from ${who}: no primary yet` })
    })

  it('a kind nobody fills is a warning, not a lock', () => {
    const r = cards({ agentList: [live('pay')], gates: [gate('pay')],
      approvers: [{ kind: 'primary', reachable: false, viewer_fills: false }] })
    expect(r.own[0].gateLine.tone).toBe('warn')
    expect(r.own[0].gateLine.text).toMatch(/nobody fills it yet/)
  })

  it('without an approvers list the gate entry\'s own reach decides (never "nobody" by default)', () => {
    const reach = (r) => cards({ agentList: [live('pay')], gates: [gate('pay', { approver_reachable: r })], approvers: [] })
    expect(reach(true).own[0].gateLine).toEqual({ tone: 'locked', text: 'Needs approval from the primary contact' })
    expect(reach(false).own[0].gateLine.tone).toBe('warn')
  })

  it('a gate keyed on the directory finds the card whose frontmatter name differs', () => {
    const r = cards({ agentList: [live('Weekly Report', { dir: 'weekly-report' })], gates: [gate('weekly-report')] })
    expect(r.own[0].gate.skill_name).toBe('weekly-report')
    expect(r.unmatchedGates).toEqual([])
  })

  it('an existing gate is written under its own key; only a new one takes the name', () => {
    const named = live('report', { dir: 'weekly-report' })
    const gated = cards({ agentList: [named], gates: [gate('weekly-report')] })
    expect(gated.own[0].gateKey).toBe('weekly-report')     // clear / re-point the gate that exists
    const fresh = cards({ agentList: [named] })
    expect(fresh.own[0].gateKey).toBe('report')            // a new gate: the name a request types
    const shared = cards({ agentList: [live('shared-one', { source: 'platform', dir: 'shared-pkg' })],
      assigned: [row('shared-one')], library: [lib('shared-one')], gates: [gate('Shared-Pkg')] })
    expect(shared.shared[0].gateKey).toBe('shared-pkg')
  })

  it('"approval: recommended" and not gated warns the owner only', () => {
    const own = live('pay', { approval: 'recommended' })
    expect(cards({ agentList: [own] }).own[0].gateLine).toEqual(
      { tone: 'warn', text: 'Author recommends approval: not gated' })
    expect(cards({ agentList: [own], canManage: false }).own[0].gateLine).toBeNull()
    const r = cards({ assigned: [row('lib')], library: [lib('lib', { approval: 'recommended' })] })
    expect(r.shared[0].gateLine.text).toBe('Author recommends approval: not gated')
  })

  it('a gate with no matching skill is kept on its own card — only when a list exists', () => {
    const r = cards({ agentList: [live('a')], gates: [gate('gone')] })
    expect(r.unmatchedGates).toHaveLength(1)
    expect(r.unmatchedGates[0].gateLine.text).toBe("Not in this agent's skills list: gate kept")
    expect(r.unmatchedGates[0].controls.clear).toBe(true)
    expect(cards({ agentListState: 'none', gates: [gate('gone')] }).unmatchedGates).toEqual([])
    expect(cards({ agentList: [live('a')], gates: [gate('gone')], canManage: false })
      .unmatchedGates[0].controls.clear).toBe(false)
  })

  it('a gate on an assigned skill not yet in the agent is matched, not "gone"', () => {
    const r = cards({ agentList: [live('a')], assigned: [row('later')], library: [lib('later')], gates: [gate('later')] })
    expect(r.unmatchedGates).toEqual([])
    expect(r.shared[0].gate.skill_name).toBe('later')
  })
})

describe('controls — role, ephemeral and system', () => {
  it('the owner or an admin gets the approval row and unassign; a viewer gets neither', () => {
    const r = cards({ agentList: [live('a')], assigned: [row('s')], library: [lib('s')] })
    expect(r.own[0].controls.approval).toBe(true)
    expect(r.shared[0].controls.unassign.show).toBe(true)
    const v = cards({ agentList: [live('a')], assigned: [row('s')], library: [lib('s')], canManage: false })
    expect(v.own[0].controls.approval).toBe(false)
    expect(v.shared[0].controls.unassign.show).toBe(false)
  })

  it('no approval controls on an ephemeral agent or the system agent', () => {
    expect(cards({ agentList: [live('a')], isEphemeral: true }).own[0].controls.approval).toBe(false)
    expect(cards({ agentList: [live('a')], isSystem: true }).own[0].controls.approval).toBe(false)
  })

  it('a set-only member cannot be unassigned on its own', () => {
    const r = cards({ assigned: [row('m', { individual: false, via_sets: ['kit'] })], library: [lib('m')] })
    expect(r.shared[0].controls.unassign).toEqual(
      { show: true, disabled: true, title: 'Assigned via kit: unassign the set to remove it' })
  })

  it('a name that cannot carry a gate disables the toggle with the reason', () => {
    const r = cards({ agentList: [live('Has Space', { dir: 'also bad' })] })
    expect(r.own[0].gateKey).toBeNull()
    expect(r.own[0].controls.toggleDisabled).toMatch(/can't carry a gate/)
  })

  it('with the gate map unread, every approval toggle is held, with the reason', () => {
    const r = cards({ agentList: [live('daily')], assigned: [row('shared-one')], library: [lib('shared-one')],
      gatesKnown: false })
    expect(r.own[0].controls.toggleDisabled).toMatch(/couldn't be read/)
    expect(r.shared[0].controls.toggleDisabled).toMatch(/couldn't be read/)
    const viewer = cards({ agentList: [live('daily')], gatesKnown: false, canManage: false })
    expect(viewer.own[0].controls.toggleDisabled).toBeNull()      // no approval row to hold
  })
})

describe('shared badges and the note line', () => {
  it('via set, deprecated, conflict and the last sync verdict', () => {
    const r = cards({
      agentList: [live('a', { source: 'platform' })],
      assigned: [row('a', { individual: false, via_sets: ['kit'] })],
      library: [lib('a', { deprecated: true, superseded_by: 'b' })],
      injectionResults: { a: { status: 'injected', warnings: [] } },
    })
    const labels = r.shared[0].badges.map((b) => b.label)
    // The facts that need acting on come first; the set provenance — the one
    // badge that can grow long — comes last, whole on hover, so it can never
    // push "name conflict" or "failed" out of the fixed badge area.
    expect(labels).toEqual(['deprecated', 'synced', 'via kit'])
    expect(r.shared[0].badges.at(-1).title).toBe('Assigned via kit')
    expect(r.shared[0].note).toMatchObject({ text: 'Superseded by b', testid: 'skill-superseded-assigned-a' })
  })

  it('one delivery warning is shown in words, several as a count with details', () => {
    const one = cards({ assigned: [row('a')], library: [lib('a')],
      injectionResults: { a: { status: 'unchanged', warnings: ['missing_env:GH_TOKEN', 'deprecated:b'] } } })
    expect(one.shared[0].note.text).toBe("GH_TOKEN is not set in this agent's environment")
    const two = cards({ assigned: [row('a')], library: [lib('a')],
      injectionResults: { a: { status: 'unchanged', warnings: ['missing_env:X', 'missing_binary:jq'] } } })
    expect(two.shared[0].note).toMatchObject({ text: '2 delivery warnings', detail: true })
  })

  it('the conflict note wins and opens the details', () => {
    const r = cards({ assigned: [row('dup', { delivery_status: 'conflict' })], library: [lib('dup')],
      conflictNames: new Set(['dup']) })
    expect(r.shared[0].note).toMatchObject({ detail: true, testid: 'skill-conflict-note' })
    expect(r.shared[0].badges.map((b) => b.label)).toContain('name conflict')
  })
})

describe('a skill the runtime refuses to run (trinity-enterprise#1382)', () => {
  const SHELL = { run_refusal: 'shell_line' }

  it('an own card says so first after the mode chip, in words, with the fix on hover', () => {
    const r = cards({
      agentList: [live('deploy', { ...SHELL, automation: 'manual', user_invocable: false, script: 'x.sh' }), live('plain')],
    })
    const deploy = r.own.find((c) => c.name === 'deploy')
    expect(deploy.runRefusal).toBe('shell_line')
    expect(deploy.badges[0]).toMatchObject({
      label: "won't run on OpenCode", variant: 'warning', dot: true, testid: 'skill-run-refusal-deploy',
    })
    expect(deploy.badges[0].title).toBe(RUN_REFUSALS.shell_line.title)
    expect(deploy.badges[0].title).toContain('shell line')
    expect(deploy.badges[0].title).toContain('run the command with its shell tool')
    const plain = r.own.find((c) => c.name === 'plain')
    expect(plain.runRefusal).toBeNull()
    expect(plain.badges).toEqual([])
  })

  it('Run stays offered: the refusal at run time is the authority', () => {
    const r = cards({ agentList: [live('deploy', SHELL)] })
    expect(r.own[0].run).toEqual({ enabled: true, title: 'Run now' })
  })

  it('a shared card says it from the copy the agent holds', () => {
    const r = cards({
      agentList: [live('lib-one', { ...SHELL, source: 'platform' })],
      assigned: [row('lib-one')], library: [lib('lib-one')],
      injectionResults: { 'lib-one': { status: 'injected', warnings: [] } },
    })
    expect(r.shared[0].runRefusal).toBe('shell_line')
    expect(r.shared[0].badges.map((b) => b.label)).toEqual(["won't run on OpenCode", 'synced'])
  })

  it('with a name conflict only the own copy, which is what runs, says it', () => {
    const r = cards({
      agentList: [live('dup', SHELL)], assigned: [row('dup', { delivery_status: 'conflict' })],
      library: [lib('dup')], conflictNames: new Set(['dup']),
    })
    expect(r.own[0].runRefusal).toBe('shell_line')
    expect(r.shared[0].runRefusal).toBeNull()
  })

  it('an unknown code, no code, or an older image says nothing', () => {
    expect(runRefusalOf({ run_refusal: 'something_else' })).toBeNull()
    expect(runRefusalOf({ run_refusal: null })).toBeNull()
    expect(runRefusalOf({})).toBeNull()
    expect(runRefusalOf(null)).toBeNull()
  })
})

describe('mode chip, names and labels', () => {
  it('relabels the author\'s automation value by meaning (Q4)', () => {
    expect(modeChip('autonomous')).toMatchObject({ label: 'runs unattended', variant: 'autonomous' })
    expect(modeChip('gated')).toMatchObject({ label: 'asks mid-run', variant: 'info' })
    expect(modeChip('manual')).toMatchObject({ label: 'start by hand', variant: 'neutral' })
    expect(modeChip('gated').title).toBe('automation: gated')
    expect(modeChip('custom')).toMatchObject({ label: 'custom', variant: 'neutral' })
    expect(modeChip(null)).toBeNull()
    expect(modeChip('')).toBeNull()
  })

  it('a gate key is the name when it can carry one, else the directory, lower-cased', () => {
    expect(gateKeyFor({ name: 'Pay-Invoice', dir: 'x' })).toBe('pay-invoice')
    expect(gateKeyFor({ name: 'Pay Invoice', dir: 'pay-invoice' })).toBe('pay-invoice')
    expect(gateKeyFor({ name: 'a b', dir: 'c d' })).toBeNull()
    expect(SKILL_NAME_RE.test('-nope')).toBe(false)
  })

  it('kind labels never name a person', () => {
    expect(kindLabel('primary')).toBe('the primary contact')
    expect(kindLabel('approver')).toBe('an approver')
    expect(kindOptionLabel('primary')).toBe('Primary contact')
    expect(kindOptionLabel('approver')).toBe('Approver')
    expect(kindLabel('something')).toBe('something')
  })
})
