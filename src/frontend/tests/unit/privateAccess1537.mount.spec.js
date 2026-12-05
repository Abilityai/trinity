// @vitest-environment jsdom
/**
 * abilityai/trinity-enterprise#1537 — the host's Tailscale key on the person's own tailnet.
 *
 * The host signs in interactively, so its node key expires on the tailnet's schedule (180 days by
 * default; only the tailnet's admin can turn expiry off for one machine, in the admin console's
 * Machines page). At the join the person is told so in one sentence; once the host reports its key
 * expiry (`record.switch.key_expiry`, the switch's `joined` answer), the panel warns 30 days ahead
 * and once it has passed. Mounted through the real PrivateAccessFlow and store; the record is read
 * through a faked api seam.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

let record
vi.mock('@/api', () => ({
  default: {
    get: vi.fn(async () => ({ data: record })),
    post: vi.fn(async () => ({ data: record })),
  },
}))
vi.mock('@/components/assistant/AssistantLocalMove.vue', () => ({ default: { template: '<div />' } }))

import PrivateAccessFlow from '@/components/privateAccess/PrivateAccessFlow.vue'
import { KEY_EXPIRY_NOTE, keyExpiryWarning, steps } from '@/utils/privateAccess'

const NOW = Date.parse('2027-01-10T12:00:00Z')
const DAY = 24 * 60 * 60 * 1000
const URL = 'https://trinity-ss-x.tail0d519f.ts.net'
const own = (state, sw) => ({ available: true, method: 'own_tailnet', state, invitation: null, proof: null,
  agent_access: state === 'closed', reason: null, updated_at: '2027-01-01T10:00:00+00:00', switch: sw })
const joined = (keyExpiry) => ({ state: 'joined', url: URL, key_expiry: keyExpiry })
const iso = (t) => new Date(t).toISOString()

describe('the words', () => {
  it('says at the join, in one sentence, that Tailscale will ask to renew the key and how to switch that off', () => {
    const invite = steps(own('invited', { state: 'waiting', url: null })).find((s) => s.key === 'invitation')
    expect(invite.text).toContain(KEY_EXPIRY_NOTE)
    expect(KEY_EXPIRY_NOTE).toMatch(/renew this machine's key/)
    expect(KEY_EXPIRY_NOTE).toMatch(/Disable key expiry/)
    expect(KEY_EXPIRY_NOTE.split(/[.;]\s/).length).toBeLessThanOrEqual(2)
  })

  it('warns nothing far from the expiry, with no expiry, or on the share method', () => {
    expect(keyExpiryWarning(own('closed', joined(iso(NOW + 90 * DAY))), NOW)).toBe('')
    expect(keyExpiryWarning(own('closed', joined('')), NOW)).toBe('')
    expect(keyExpiryWarning(own('closed', joined('not a time')), NOW)).toBe('')
    expect(keyExpiryWarning({ ...own('closed', joined(iso(NOW + DAY))), method: 'share' }, NOW)).toBe('')
    expect(keyExpiryWarning(own('closed', { state: 'left', key_expiry: iso(NOW + DAY) }), NOW)).toBe('')
  })

  it('warns within 30 days with the date, the days left and what to do', () => {
    const w = keyExpiryWarning(own('closed', joined('2027-01-30T09:00:00Z')), NOW)
    expect(w).toContain('2027-01-30')
    expect(w).toMatch(/in 20 days/)
    expect(w).toMatch(/Disable key expiry/)
    expect(w).toMatch(/public door is closed/)
    expect(keyExpiryWarning(own('proven', joined('2027-01-30T09:00:00Z')), NOW)).not.toMatch(/public door is closed/)
  })

  it('says so once the key has expired', () => {
    expect(keyExpiryWarning(own('closed', joined(iso(NOW - DAY))), NOW)).toMatch(/expired on/)
  })
})

describe('the panel', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.setSystemTime(NOW)
    setActivePinia(createPinia())
  })
  afterEach(() => vi.useRealTimers())

  const flow = async () => {
    const w = mount(PrivateAccessFlow, { props: { reopenable: true }, attachTo: document.body })
    await flushPromises()
    return w
  }

  it('shows the warning on a closed instance whose key expires soon', async () => {
    record = own('closed', joined(iso(NOW + 5 * DAY)))
    const w = await flow()
    const note = w.get('[data-testid="private-access-key-expiry"]')
    expect(note.attributes('role')).toBe('note')
    expect(note.text()).toMatch(/in 5 days/)
    w.unmount()
  })

  it('shows none while the key is far from expiring', async () => {
    record = own('closed', joined(iso(NOW + 120 * DAY)))
    const w = await flow()
    expect(w.find('[data-testid="private-access-key-expiry"]').exists()).toBe(false)
    w.unmount()
  })
})
