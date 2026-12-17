/**
 * trinity-enterprise#1456 — private access on the own-tailnet method: the instance joins the
 * person's own Tailscale tailnet from a sign-in link it makes itself, then answers at a new
 * address. The steps read the host's answer (`record.switch`) as well as the gateway's record.
 */
import { describe, expect, it } from 'vitest'
import { steps, stillMoving, tailnetAddress } from '../../src/utils/privateAccess'

const OWN = (state, host, extra = {}) => ({ available: true, method: 'own_tailnet', state, invitation: null,
  switch: host ? { state: host, url: host === 'joined' ? 'https://trinity-ss-x.tail0d519f.ts.net' : null } : null, ...extra })
const status = (record) => Object.fromEntries(steps(record).map((s) => [s.key, s.status]))
const step = (record, key) => steps(record).find((s) => s.key === key)

describe('own-tailnet steps', () => {
  it('waits while the link is being made', () => {
    expect(status(OWN('asked', null))).toMatchObject({ invitation: 'waiting', check: 'todo' })
    expect(step(OWN('asked', null), 'invitation').text).toMatch(/sign-in link/)
  })

  it('asks the person to use the link while it waits', () => {
    const r = OWN('invited', 'waiting', { invitation: 'ready' })
    expect(status(r)).toMatchObject({ invitation: 'current', check: 'todo' })
    expect(step(r, 'invitation').text).toMatch(/30 minutes/)
    expect(tailnetAddress(r)).toBe('')
  })

  it('moves to the check at the new address once joined, with the first-load wait said', () => {
    const r = OWN('invited', 'joined')
    expect(status(r)).toMatchObject({ invitation: 'done', check: 'current' })
    expect(tailnetAddress(r)).toBe('https://trinity-ss-x.tail0d519f.ts.net')
    expect(step(r, 'check').text).toMatch(/10 to 20 seconds/)
  })

  it('says an unused link ran out', () => {
    expect(step(OWN('invited', 'join_failed'), 'invitation').text).toMatch(/not used in time/)
  })

  it('keeps reading while the link waits, and stops once joined', () => {
    expect(stillMoving(OWN('invited', 'waiting'))).toBe(true)
    expect(stillMoving(OWN('invited', 'joined'))).toBe(false)
  })

  it('never takes an address that is not https', () => {
    expect(tailnetAddress({ ...OWN('invited', 'joined'), switch: { state: 'joined', url: 'javascript:alert(1)' } })).toBe('')
  })

  it('leaves the share method as it was', () => {
    const share = { available: true, method: 'share', state: 'invited', invitation: 'ready', switch: { state: 'joined', url: 'https://x' } }
    expect(step(share, 'invitation').title).toBe('Open your invitation')
    expect(tailnetAddress(share)).toBe('')
  })
})
