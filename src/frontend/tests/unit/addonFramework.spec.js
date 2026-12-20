/**
 * ADDON-002 — the pure helpers behind Settings › Add-ons: state and health
 * badges, the plain-words capability list shown before approval, hook rows.
 */
import { describe, expect, it } from 'vitest'
import {
  addonHealthBadge,
  addonNavLinks,
  addonStateBadge,
  capabilityLines,
  failureModeOverrides,
  hookModesFor,
  hookRows,
  isAddonEnabled,
  needsApproval,
  observedLine,
} from '@/utils/addons'

const GUARD = {
  id: 'guard',
  name: 'Guard',
  state: 'pending_approval',
  capabilities: ['events', 'policy_hooks', 'agent_tools', 'reports', 'platform'],
  events: { types: [{ type: 'audit.recorded', wired: true }, { type: 'ask.created', wired: false }] },
  policy_hooks: [
    { site: 'agent.start', timeout_ms: 1500, effective_failure_mode: 'fail_closed', security: true, wired: true, mode: 'enforce' },
    { site: 'credentials.inject', timeout_ms: 800, effective_failure_mode: 'fail_open', security: true, wired: false, mode: 'enforce' },
  ],
  agent_tools: [{ name: 'run_query', description: 'x' }],
  nav: { label: 'Guard' },
}

describe('state', () => {
  it.each([
    ['enabled', 'Enabled', 'success'],
    ['disabled', 'Disabled', 'neutral'],
    ['pending_approval', 'Needs approval', 'warning'],
    ['approval_stale', 'Re-approval needed', 'warning'],
    ['incompatible', 'Incompatible', 'danger'],
    [undefined, 'Enabled', 'success'],
  ])('%s', (state, label, variant) => {
    expect(addonStateBadge(state)).toEqual({ label, variant })
  })
  it('a v1 summary without state counts as enabled', () => {
    expect(isAddonEnabled({ id: 'x' })).toBe(true)
    expect(isAddonEnabled(GUARD)).toBe(false)
    expect(needsApproval(GUARD)).toBe(true)
    expect(needsApproval({ state: 'disabled' })).toBe(false)
  })
  it('health', () => {
    expect(addonHealthBadge(null)).toBe(null)
    expect(addonHealthBadge({ status: 'down' })).toEqual({ label: 'Down', variant: 'danger' })
  })
})

describe('nav', () => {
  it('only an enabled add-on gets a nav link', () => {
    expect(addonNavLinks([GUARD], '/')).toEqual([])
    expect(addonNavLinks([{ ...GUARD, state: 'enabled' }], '/').map((l) => l.to)).toEqual(['/addons/guard'])
  })
})

describe('capabilityLines', () => {
  it('says in plain words what approval grants', () => {
    const lines = capabilityLines(GUARD)
    expect(lines[0]).toContain('every audit log entry')
    expect(lines[1]).toContain('starting an agent')
    expect(lines[1]).toContain('refused')
    expect(lines[2]).toContain('injecting credentials')
    expect(lines[2]).toContain('allowed')
    expect(lines.join(' ')).toContain('run_query')
    expect(lines.join(' ')).toContain('emergency stop')
    expect(lines.join(' ')).toContain('reports')
  })
  it('nothing for a UI-only add-on', () => {
    expect(capabilityLines({ id: 'x' })).toEqual([])
  })
})

describe('hookRows', () => {
  it('flags a fail-open security hook and says whether the site is wired', () => {
    const rows = hookRows(GUARD)
    expect(rows.map((r) => [r.site, r.risky, r.wired])).toEqual([
      ['agent.start', false, true],
      ['credentials.inject', true, false],
    ])
  })
})

describe('hook modes (enforce | observe)', () => {
  const A = {
    id: 'guard',
    state: 'enabled',
    capabilities: ['policy_hooks'],
    policy_hooks: [
      { site: 'agent.start', timeout_ms: 1500, effective_failure_mode: 'fail_closed', security: true, wired: true, mode: 'observe', failure_mode_override: null,
        observed: { would_deny: 2, errors: 1, last_reason: 'image not in a profile', last_agent: 'a1', last_at: '2026-12-06T10:00:00Z' } },
      { site: 'channel.outbound', timeout_ms: 800, effective_failure_mode: 'fail_open', security: false, wired: true, mode: 'enforce', failure_mode_override: 'fail_open',
        observed: { would_deny: 0, errors: 0 } },
    ],
  }

  it('rows carry the mode; a summary without one is observe', () => {
    expect(hookRows(A).map((r) => [r.site, r.enforce])).toEqual([['agent.start', false], ['channel.outbound', true]])
    expect(hookRows({ policy_hooks: [{ site: 'agent.start' }] })[0].enforce).toBe(false)
  })

  it('an observe hook is described as never blocking', () => {
    const lines = capabilityLines(A)
    expect(lines[0]).toBe('Checks starting an agent in observe mode: its decisions are recorded and never block.')
    expect(lines[1]).toContain('Can refuse sending an outbound channel message')
  })

  it('the modes to send keep the others and apply the change', () => {
    expect(hookModesFor(A)).toEqual({ 'agent.start': 'observe', 'channel.outbound': 'enforce' })
    expect(hookModesFor(A, { 'agent.start': 'enforce' })).toEqual({ 'agent.start': 'enforce', 'channel.outbound': 'enforce' })
    // a new approval observes: the summary of an unapproved add-on says observe
    expect(hookModesFor({ policy_hooks: [{ site: 'agent.start' }] })).toEqual({ 'agent.start': 'observe' })
  })

  it('admin failure-mode overrides are carried over, or null when there are none', () => {
    expect(failureModeOverrides(A)).toEqual({ 'channel.outbound': 'fail_open' })
    expect(failureModeOverrides({ policy_hooks: [{ site: 'agent.start', failure_mode_override: null }] })).toBe(null)
  })

  it('observed counts read as one line, empty when there is nothing', () => {
    expect(observedLine(A.policy_hooks[0])).toBe('Would have refused 2 · no decision 1 · last: image not in a profile (a1)')
    expect(observedLine(A.policy_hooks[1])).toBe('')
    expect(observedLine({})).toBe('')
  })
})
