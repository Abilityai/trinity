/**
 * ent#1912 — the words of the Connect my computer dialog, as pure functions.
 */
import { describe, it, expect } from 'vitest'
import {
  refusalSentence, refusalCode, accessOffSentence, formatRemaining, countdownText, isWorkspaceOnlyRole,
} from '@/utils/connectComputer'

const SNAKE = /\b[a-z]+_[a-z_]+\b/

describe('connectComputer words', () => {
  it.each([
    'workspace_only', 'human_only', 'external_mcp_access_off', 'external_mcp_access_unverified',
    'connect_rate_limited', 'connect_unavailable', '', 'something_new',
  ])('gives %s a plain sentence with no field name', (code) => {
    const s = refusalSentence(code)
    expect(s.length).toBeGreaterThan(10)
    expect(s).not.toMatch(SNAKE)
  })

  it('names who turned outside access off and the next step, by role', () => {
    const admin = accessOffSentence({ enabled: false, set_by: 'private_access' }, { isAdmin: true })
    expect(admin).toContain('turned off by private access')
    expect(admin).toContain('Turn on External MCP access')
    const other = accessOffSentence({ enabled: false }, { isAdmin: false })
    expect(other).toContain('Ask an admin to turn on outside access in Settings → MCP Keys')
    expect(other).not.toMatch(SNAKE)
  })

  it('reads the refusal code out of an error answer', () => {
    expect(refusalCode({ response: { data: { detail: { code: 'connect_unavailable' } } } })).toBe('connect_unavailable')
    expect(refusalCode({ response: { data: { detail: 'text' } } })).toBe('')
    expect(refusalCode(new Error('x'))).toBe('')
  })

  it('formats the countdown as m:ss, never negative', () => {
    expect(formatRemaining(600)).toBe('10:00')
    expect(formatRemaining(61)).toBe('1:01')
    expect(formatRemaining(-3)).toBe('0:00')
    expect(countdownText(9)).toBe('Works once, for 0:09 more.')
  })

  it('treats user and unknown roles as Workspace-only, the ladder from operator up as not', () => {
    expect(isWorkspaceOnlyRole('user')).toBe(true)
    expect(isWorkspaceOnlyRole(undefined)).toBe(true)
    for (const r of ['operator', 'creator', 'admin']) expect(isWorkspaceOnlyRole(r)).toBe(false)
  })
})
