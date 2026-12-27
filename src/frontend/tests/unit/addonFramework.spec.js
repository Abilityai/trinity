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
  hookRows,
  isAddonEnabled,
  needsApproval,
} from '@/utils/addons'

const GUARD = {
  id: 'guard',
  name: 'Guard',
  state: 'pending_approval',
  capabilities: ['events', 'policy_hooks', 'agent_tools', 'reports', 'platform'],
  events: { types: [{ type: 'audit.recorded', wired: true }, { type: 'ask.created', wired: false }] },
  policy_hooks: [
    { site: 'agent.start', timeout_ms: 1500, effective_failure_mode: 'fail_closed', security: true, wired: true },
    { site: 'credentials.inject', timeout_ms: 800, effective_failure_mode: 'fail_open', security: true, wired: false },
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
