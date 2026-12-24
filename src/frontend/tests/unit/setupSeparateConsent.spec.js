// @vitest-environment jsdom
/**
 * trinity-enterprise#1872 (C6) — an optional separate consent on the /setup page.
 *
 * When the registration terms are shown, the page also asks
 * `GET /api/setup/registration-terms/consent?time_zone=<browser zone>`. A
 * `{show: true, version, sentence}` answer renders its own UNTICKED box with
 * the served sentence as plain text (no link, no HTML). The submit carries
 * `separate_consent: {version, agreed, time_zone}` only when the box was shown,
 * and setup proceeds the same ticked or not. 404/500/timeout → no box.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const nav = vi.hoisted(() => ({ query: {}, hash: '' }))
const post = vi.fn()
const get = vi.fn()
const push = vi.fn()
const replace = vi.fn()
const loginWithCredentials = vi.fn()
let claimRequired = 'instance-id'

vi.mock('axios', () => {
  const instance = {
    get: (...a) => get(...a),
    post: (...a) => post(...a),
    defaults: { headers: { common: {} } },
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
  }
  return { default: { ...instance, create: vi.fn(() => instance) } }
})
vi.mock('vue-router', () => ({
  useRoute: () => ({ query: nav.query, hash: nav.hash, params: {} }),
  useRouter: () => ({ push, replace }),
}))
vi.mock('../../src/router', () => ({
  clearSetupCache: vi.fn(),
  getSetupClaimRequired: () => claimRequired,
}))
vi.mock('../../src/components/TrinityMark.vue', () => ({ default: { template: '<span />' } }))

// eslint-disable-next-line import/first
import SetupPassword from '../../src/views/SetupPassword.vue'
// eslint-disable-next-line import/first
import { useAuthStore } from '../../src/stores/auth'

const PW = 'Sup3rSecret!!'
const CODE = 'b'.repeat(64)
const EMAIL = 'owner@example.com'
const TERMS_URL = '/api/setup/registration-terms'
const TERMS = {
  version: 'v3',
  title: 'Service terms',
  text: '## Use\nBe **kind**.<img src=x onerror="alert(1)"><script>window.__pwned=1</script>',
  url: 'https://example.com/terms',
}

const httpError = (status, data = {}) => Object.assign(new Error(`HTTP ${status}`), { response: { status, data } })

const CONSENT_URL = '/api/setup/registration-terms/consent'
const SHA = 'ab'.repeat(32)
const OFFER = { show: true, version: 'c1', sha256: SHA, sentence: 'You may agree to a separate consent. <a href="https://evil.example">x</a><b>y</b>' }

function answers(consent) {
  get.mockImplementation(async (url) => {
    if (url === TERMS_URL) return { data: TERMS }
    if (url === CONSENT_URL) {
      if (consent instanceof Error) throw consent
      return { data: consent }
    }
    throw new Error(`unexpected GET ${url}`)
  })
}

async function mountLinkPage() {
  nav.hash = `#claim=${CODE}&email=${encodeURIComponent(EMAIL)}`
  const w = mount(SetupPassword, { attachTo: document.body })
  useAuthStore().loginWithCredentials = loginWithCredentials
  await flushPromises()
  await w.find('#password').setValue(PW)
  await w.find('#confirmPassword').setValue(PW)
  return w
}

const box = (w) => w.find('[data-testid="separate-consent"]')

async function submit(w) {
  post.mockResolvedValue({ data: { email_registered: true } })
  loginWithCredentials.mockResolvedValue(true)
  await w.find('#acceptRegistrationTerms').setValue(true)
  expect(w.find('button.cta').attributes('disabled')).toBeUndefined()
  await w.find('form').trigger('submit')
  await flushPromises()
  expect(post).toHaveBeenCalledTimes(1)
  return post.mock.calls[0][1]
}

beforeEach(() => {
  setActivePinia(createPinia())
  for (const f of [post, get, push, replace, loginWithCredentials]) f.mockReset()
  sessionStorage.clear()
  document.body.innerHTML = ''
  nav.query = {}
  nav.hash = ''
  claimRequired = 'instance-id'
})

describe('separate consent on the setup page', () => {
  it.each([
    ['404', httpError(404)],
    ['500', httpError(500)],
    ['timeout', Object.assign(new Error('timeout'), { code: 'ECONNABORTED' })],
    ['show false', { show: false }],
    ['no sentence', { show: true, version: 'c1', sha256: 'ab'.repeat(32), sentence: '' }],
    ['no hash', { show: true, version: 'c1', sentence: 'shown text' }],
    ['malformed hash', { show: true, version: 'c1', sha256: 'XYZ', sentence: 'shown text' }],
  ])('%s: no box, and setup proceeds without a decision', async (_n, consent) => {
    answers(consent)
    const w = await mountLinkPage()
    expect(box(w).exists()).toBe(false)
    const body = await submit(w)
    expect(body).not.toHaveProperty('separate_consent')
    expect(body.registration_terms_version).toBe('v3')
  })

  it('asks with the browser time zone and nothing from the link', async () => {
    answers(OFFER)
    await mountLinkPage()
    const call = get.mock.calls.find((c) => c[0] === CONSENT_URL)
    const tz = Intl.DateTimeFormat().resolvedOptions().timeZone
    expect(call[1].params).toEqual({ time_zone: tz })
    expect(JSON.stringify(get.mock.calls)).not.toContain(CODE)
    expect(JSON.stringify(get.mock.calls)).not.toContain('owner')
  })

  it('renders a separate, unticked box with the sentence as plain text and no link', async () => {
    answers(OFFER)
    const w = await mountLinkPage()
    const b = box(w)
    expect(b.exists()).toBe(true)
    const input = b.find('input[type="checkbox"]')
    expect(input.element.checked).toBe(false)
    expect(input.attributes('id')).not.toBe('acceptRegistrationTerms')
    expect(b.find('label').text()).toBe(OFFER.sentence)
    expect(b.find('a').exists()).toBe(false)
    expect(b.find('b').exists()).toBe(false)
  })

  it('the submit waits on the terms tick only, never on the consent box', async () => {
    answers(OFFER)
    const w = await mountLinkPage()
    await w.find('#acceptRegistrationTerms').setValue(true)
    expect(box(w).find('input').element.checked).toBe(false)
    expect(w.find('button.cta').attributes('disabled')).toBeUndefined()
  })

  it('unticked: posts agreed false and setup proceeds', async () => {
    answers(OFFER)
    const w = await mountLinkPage()
    const body = await submit(w)
    expect(body.separate_consent).toEqual({
      version: 'c1', sha256: SHA, agreed: false, time_zone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    })
    expect(loginWithCredentials).toHaveBeenCalled()
  })

  it('ticked: posts agreed true and setup proceeds', async () => {
    answers(OFFER)
    const w = await mountLinkPage()
    await box(w).find('input').setValue(true)
    const body = await submit(w)
    expect(body.separate_consent.agreed).toBe(true)
    expect(body.separate_consent.version).toBe('c1')
    expect(body.separate_consent.sha256).toBe(SHA)
    expect(loginWithCredentials).toHaveBeenCalled()
  })
})
