// @vitest-environment jsdom
/**
 * Trusted-header SSO on the login page: when the backend reports it on
 * (`trusted_header_sso_enabled` on /api/auth/mode), the page signs the person
 * in on load with no click and goes straight to the app. A person not on the
 * allow-list sees "permission denied". The email-code and admin options stay
 * reachable behind a small link. Mounted, because the gates are template
 * predicates and onMounted flow.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import axios from 'axios'

const push = vi.fn()
vi.mock('vue-router', () => ({
  useRouter: () => ({ push, replace: vi.fn() }),
  useRoute: () => ({ query: {}, path: '/login' }),
}))

import Login from '../../src/views/Login.vue'
import { useAuthStore, SSO_AUTO_SUPPRESS_KEY } from '../../src/stores/auth'

async function render({ sso = true, emailCode = true, auto = null, suppressed = false } = {}) {
  if (suppressed) sessionStorage.setItem(SSO_AUTO_SUPPRESS_KEY, '1')
  setActivePinia(createPinia())
  const store = useAuthStore()
  store.$patch({
    modeDetected: true,
    isLoading: false,
    emailAuthEnabled: emailCode,
    emailCodeLoginEnabled: emailCode,
    trustedHeaderSsoEnabled: sso,
  })
  store.fetchSsoProviders = vi.fn().mockResolvedValue([])
  store.loginWithTrustedHeader = vi.fn(auto || (async () => false))
  const w = mount(Login)
  await flushPromises()
  return { w, store }
}

const ssoButton = (w) => w.find('[data-testid="login-trusted-sso"]')
const otherLink = (w) => w.find('[data-testid="login-other-methods"]')
const adminButton = (w) => w.findAll('button').find((b) => b.text().includes('Admin Login'))

beforeEach(() => {
  sessionStorage.clear()
  push.mockClear()
  window.location.hash = ''
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('Login — automatic SSO sign-in', () => {
  it('signs a verified person straight in on load, no click', async () => {
    const { store } = await render({ auto: async () => true })
    expect(store.loginWithTrustedHeader).toHaveBeenCalledTimes(1)
    expect(store.loginWithTrustedHeader).toHaveBeenCalledWith({ silent: true })
    expect(push).toHaveBeenCalled()
  })

  it('not on the allow-list: the permission-denied card, no account, no redirect', async () => {
    const { w } = await render({
      auto: async function () {
        useAuthStore().authError = 'Permission denied. Your email is not on the list.'
        return false
      },
    })
    expect(push).not.toHaveBeenCalled()
    expect(w.text()).toContain('Permission denied')
  })

  it('any other failure falls back to the SSO button and the other-methods link', async () => {
    const { w, store } = await render({ auto: async () => false })
    expect(push).not.toHaveBeenCalled()
    expect(ssoButton(w).exists()).toBe(true)
    expect(otherLink(w).exists()).toBe(true)
    expect(w.find('#email').exists()).toBe(false)
    expect(store.authError).toBeNull()
  })

  it('does not auto-sign-in again after a sign-out in this tab', async () => {
    const { w, store } = await render({ suppressed: true })
    expect(store.loginWithTrustedHeader).not.toHaveBeenCalled()
    expect(ssoButton(w).exists()).toBe(true)
  })

  it('SSO off: no attempt, no SSO button, the email form as before', async () => {
    const { w, store } = await render({ sso: false })
    expect(store.loginWithTrustedHeader).not.toHaveBeenCalled()
    expect(ssoButton(w).exists()).toBe(false)
    expect(w.find('#email').exists()).toBe(true)
  })
})

describe('Login — other sign-in methods stay reachable', () => {
  it('the small link opens the email form and Admin Login, and comes back', async () => {
    const { w } = await render({ suppressed: true })
    await otherLink(w).trigger('click')
    expect(w.find('#email').exists()).toBe(true)
    expect(adminButton(w)).toBeTruthy()
    await w.find('[data-testid="login-back-to-sso"]').trigger('click')
    expect(ssoButton(w).exists()).toBe(true)
  })

  it('email-code sign-in off: the link still reaches Admin Login', async () => {
    const { w } = await render({ suppressed: true, emailCode: false })
    await otherLink(w).trigger('click')
    expect(w.find('#email').exists()).toBe(false)
    await adminButton(w).trigger('click')
    expect(w.find('#password').exists()).toBe(true)
  })

  it('the SSO button signs in and proceeds like an email login', async () => {
    const { w, store } = await render({ suppressed: true })
    store.loginWithTrustedHeader.mockResolvedValue(true)
    await ssoButton(w).trigger('click')
    await flushPromises()
    expect(store.loginWithTrustedHeader).toHaveBeenCalledWith()
    expect(push).toHaveBeenCalled()
  })
})

describe('auth store — trusted-header SSO', () => {
  it('reads the flag from /api/auth/mode, explicit true only', async () => {
    setActivePinia(createPinia())
    const store = useAuthStore()
    const get = vi.spyOn(axios, 'get')
    get.mockResolvedValueOnce({ data: { email_auth_enabled: true, trusted_header_sso_enabled: true } })
    await store.detectAuthMode()
    expect(store.trustedHeaderSsoEnabled).toBe(true)
    get.mockResolvedValueOnce({ data: { email_auth_enabled: true } })
    await store.detectAuthMode()
    expect(store.trustedHeaderSsoEnabled).toBe(false)
  })

  it('posts client=web, finalizes with the returned token and user, clears the suppression', async () => {
    sessionStorage.setItem(SSO_AUTO_SUPPRESS_KEY, '1')
    setActivePinia(createPinia())
    const store = useAuthStore()
    store.$patch({ trustedHeaderSsoEnabled: true })
    store._finalizeLogin = vi.fn().mockResolvedValue()
    const post = vi.spyOn(axios, 'post').mockResolvedValue(
      { data: { access_token: 't0k', token_type: 'bearer', user: { email: 'a@example.com', role: 'admin' } } })
    expect(await store.loginWithTrustedHeader()).toBe(true)
    expect(post).toHaveBeenCalledWith('/api/auth/sso', { client: 'web' })
    expect(store._finalizeLogin).toHaveBeenCalledWith('t0k', { email: 'a@example.com', role: 'admin' })
    expect(sessionStorage.getItem(SSO_AUTO_SUPPRESS_KEY)).toBeNull()
  })

  it('"permission denied" is shown even on the silent automatic attempt', async () => {
    setActivePinia(createPinia())
    const store = useAuthStore()
    store.$patch({ trustedHeaderSsoEnabled: true })
    vi.spyOn(axios, 'post').mockRejectedValue({ response: { status: 403, data: { detail: 'permission denied' } } })
    expect(await store.loginWithTrustedHeader({ silent: true })).toBe(false)
    expect(store.authError).toContain('Permission denied')
  })

  it('other failures stay silent on the automatic attempt, shown on a click', async () => {
    setActivePinia(createPinia())
    const store = useAuthStore()
    store.$patch({ trustedHeaderSsoEnabled: true })
    vi.spyOn(axios, 'post').mockRejectedValue({ response: { status: 403, data: { detail: 'sso_refused' } } })
    expect(await store.loginWithTrustedHeader({ silent: true })).toBe(false)
    expect(store.authError).toBeNull()
    expect(await store.loginWithTrustedHeader()).toBe(false)
    expect(store.authError).toContain('Single sign-on failed')
  })

  it('never calls the endpoint when SSO is off', async () => {
    setActivePinia(createPinia())
    const store = useAuthStore()
    const post = vi.spyOn(axios, 'post')
    expect(await store.loginWithTrustedHeader()).toBe(false)
    expect(post).not.toHaveBeenCalled()
  })

  it('signing out suppresses the automatic sign-in for this tab', async () => {
    setActivePinia(createPinia())
    const store = useAuthStore()
    vi.spyOn(axios, 'post').mockResolvedValue({ data: {} })
    await store.logout()
    expect(sessionStorage.getItem(SSO_AUTO_SUPPRESS_KEY)).toBe('1')
  })
})
