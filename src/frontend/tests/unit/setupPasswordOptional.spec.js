// @vitest-environment jsdom
/**
 * #1930 — setup without a password when the claim is bound to an email.
 *
 * On a setup link (the claim names the admin's email) the password field is
 * optional when `/api/auth/mode` says this install signs in by an emailed
 * code; the page then posts no password and signs in with the session the
 * server returns. Anywhere else — no link, or no code sign-in — the password
 * stays required, as before.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const nav = vi.hoisted(() => ({ query: {}, hash: '' }))
const post = vi.fn()
const get = vi.fn()
const push = vi.fn()
const replace = vi.fn()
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
const CODE = 'a'.repeat(64)
const EMAIL = 'owner@example.com'

function authMode(codeSignIn) {
  get.mockImplementation(async (url) => (url === '/api/auth/mode'
    ? { data: { email_code_login_enabled: codeSignIn, email_delivery_available: codeSignIn } }
    : { data: {} }))
}

async function mountPage() {
  const w = mount(SetupPassword)
  const auth = useAuthStore()
  auth.signInWithSetupSession = vi.fn().mockResolvedValue(true)
  auth.loginWithCredentials = vi.fn().mockResolvedValue(true)
  await flushPromises()
  return { w, auth }
}

const submitDisabled = (w) => w.find('button.cta').attributes('disabled') !== undefined

beforeEach(() => {
  setActivePinia(createPinia())
  post.mockReset()
  get.mockReset()
  push.mockReset()
  replace.mockReset()
  sessionStorage.clear()
  nav.query = {}
  nav.hash = `#claim=${CODE}&email=${encodeURIComponent(EMAIL)}`
  claimRequired = 'instance-id'
})

describe('the setup password is optional on a link with code sign-in', () => {
  it('submits with no password and signs in with the returned session', async () => {
    authMode(true)
    post.mockResolvedValue({ data: { email_registered: true, access_token: 'setup-session' } })
    const { w, auth } = await mountPage()
    expect(w.find('[data-testid="password-optional-hint"]').exists()).toBe(true)
    expect(submitDisabled(w)).toBe(false)
    await w.find('form').trigger('submit')
    await flushPromises()
    const [url, body] = post.mock.calls[0]
    expect(url).toBe('/api/setup/admin-password')
    expect(body.password).toBeNull()
    expect(body.confirm_password).toBeNull()
    expect(body.claim_code).toBe(CODE)
    expect(auth.signInWithSetupSession).toHaveBeenCalledWith('setup-session')
    expect(auth.loginWithCredentials).not.toHaveBeenCalled()
    expect(push).toHaveBeenCalledWith('/')
  })

  it('a session that cannot be used lands on the login page', async () => {
    authMode(true)
    post.mockResolvedValue({ data: { email_registered: true } })
    const { w, auth } = await mountPage()
    auth.signInWithSetupSession.mockResolvedValue(false)
    await w.find('form').trigger('submit')
    await flushPromises()
    expect(push).toHaveBeenCalledWith('/login')
  })

  it('a typed password is still checked and used as before', async () => {
    authMode(true)
    post.mockResolvedValue({ data: { email_registered: true } })
    const { w, auth } = await mountPage()
    await w.find('#password').setValue('short')
    expect(submitDisabled(w)).toBe(true)
    await w.find('#password').setValue(PW)
    await w.find('#confirmPassword').setValue(PW)
    await w.find('form').trigger('submit')
    await flushPromises()
    expect(post.mock.calls[0][1].password).toBe(PW)
    expect(auth.loginWithCredentials).toHaveBeenCalledWith(EMAIL, PW)
  })
})

describe('the password stays required elsewhere', () => {
  it('without code sign-in', async () => {
    authMode(false)
    const { w } = await mountPage()
    expect(w.find('[data-testid="password-optional-hint"]').exists()).toBe(false)
    expect(submitDisabled(w)).toBe(true)
  })

  it('when the mode cannot be read', async () => {
    get.mockRejectedValue(new Error('offline'))
    const { w } = await mountPage()
    expect(submitDisabled(w)).toBe(true)
  })

  it('without a setup link', async () => {
    nav.hash = ''
    claimRequired = null
    authMode(true)
    const { w } = await mountPage()
    await w.find('#adminEmail').setValue(EMAIL)
    expect(w.find('[data-testid="password-optional-hint"]').exists()).toBe(false)
    expect(submitDisabled(w)).toBe(true)
  })
})
