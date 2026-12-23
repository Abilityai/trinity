// @vitest-environment jsdom
/**
 * trinity-enterprise#1320: the email-provider field says why the mail relay is
 * not sending for this install.
 *
 * `GET /api/settings/api-keys` carries `resend.relay_withheld`: the sentence the
 * module that registered the relay gives, or null. The field shared by the
 * first-run "Other keys" step and Settings → Integrations renders it as one
 * line under its status line, and words nothing itself. Only the email
 * provider's field shows it; an open-source build (no relay) answers null and
 * shows no line.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

// Test words only: the real sentence is the relay's, never this repo's.
const REASON = 'The relay is not sending for this install, for this test.'
let keys

vi.mock('@/api', () => ({
  default: {
    get: vi.fn(async (url) => {
      if (url === '/api/settings/api-keys') return { data: keys }
      return { data: {} }
    }),
    post: vi.fn(async () => ({ data: {} })),
    put: vi.fn(async () => ({ data: {} })),
    delete: vi.fn(async () => ({ data: {} })),
  },
}))

import PlatformKeyField from '@/components/settings/PlatformKeyField.vue'

const resend = (extra = {}) => ({ configured: false, masked: null, source: null, provider: 'console', from_address: 'noreply@example.com', ...extra })
const key = { configured: false, masked: null, source: null }

async function field(provider, firstRun = false) {
  const wrapper = mount(PlatformKeyField, { props: { provider, firstRun } })
  await flushPromises()
  return wrapper
}
const notice = (w) => w.find('[data-testid="platform-key-resend-relay-withheld"]')

beforeEach(() => {
  setActivePinia(createPinia())
  keys = { github: { ...key, relay_withheld: REASON }, gemini: { ...key, relay_withheld: REASON }, resend: resend({ relay_withheld: REASON }) }
})

describe('the email provider field', () => {
  it.each([false, true])('shows the relay\'s reason as one status line (first run: %s)', async (firstRun) => {
    const w = await field('resend', firstRun)
    expect(notice(w).exists()).toBe(true)
    expect(notice(w).text()).toBe(REASON)
    expect(notice(w).attributes('role')).toBe('status')
    expect(w.text().split(REASON).length - 1).toBe(1)
  })

  it.each([
    ['null (no relay registered: an open-source build)', null],
    ['absent (an older platform)', undefined],
    ['empty', ''],
    ['blank', '   '],
  ])('shows nothing when the reason is %s', async (_, value) => {
    keys.resend = value === undefined ? resend() : resend({ relay_withheld: value })
    const w = await field('resend')
    expect(notice(w).exists()).toBe(false)
    expect(w.find('[data-testid="platform-key-resend-status"]').exists()).toBe(true)   // the rest of the field is as before
  })
})

it.each(['github', 'gemini'])('the %s field never shows it', async (provider) => {
  const w = await field(provider)
  expect(notice(w).exists()).toBe(false)
  expect(w.text()).not.toContain(REASON)
})
