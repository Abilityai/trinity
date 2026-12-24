// @vitest-environment jsdom
/**
 * trinity-enterprise#1872 (C10; rulings I2, S6) — the first sign-in notice on
 * the terms screen.
 *
 * Mounted against a stubbed `api` and a memory-history router:
 *  - a served notice is shown under the instance's own terms as plain text,
 *    byte for byte (markup shown literally, spaces kept);
 *  - nothing is shown when none is served, or the read fails (404 on an
 *    instance without the private module, 500, a network fault);
 *  - accepting the terms carries the notice that was shown (variant, version,
 *    hash — never its text) and the browser's time zone in the ONE accept
 *    request; the server records it (round 2, item B): the browser makes no
 *    record call of its own, whatever the accept answers;
 *  - no notice shown → the accept carries none.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() }))
vi.mock('@/api', () => ({ default: api }))
const ax = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn(), defaults: { headers: { common: {} } } }))
vi.mock('axios', () => ({ default: ax }))

import TermsAcceptance from '@/views/TermsAcceptance.vue'
import { useAuthStore } from '@/stores/auth'

const CURRENT_URL = '/api/terms/current'
const ACCEPT_URL = '/api/terms/accept'
const NOTICE_URL = '/api/enterprise/assistant/analytics/notice'
const SHA = 'b'.repeat(64)
const NOTICE = Object.freeze({ variant: 'region', version: 'n-fake-1', sha256: SHA, text: '  FAKE notice <b>bold?</b> — end. ' })

const Blank = { template: '<div />' }

function current() {
  return { data: { required: true, version: '2026-11', title: 'House rules', text: 'Be kind.', accepted: false, is_default: false } }
}

function refusal(status, detail = {}) {
  const e = new Error(`HTTP ${status}`)
  e.response = { status, data: { detail } }
  return e
}

function serve(notice) {
  api.get.mockImplementation((url) => {
    if (url === CURRENT_URL) return Promise.resolve(current())
    if (url === NOTICE_URL) return notice instanceof Error ? Promise.reject(notice) : Promise.resolve({ data: { notice } })
    return Promise.reject(new Error(url))
  })
}

async function mountAt() {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/terms', component: TermsAcceptance }, { path: '/workspace', component: Blank }, { path: '/', component: Blank }],
  })
  await router.push('/terms')
  await router.isReady()
  const wrapper = mount(TermsAcceptance, { global: { plugins: [router] } })
  await flushPromises()
  return { wrapper, router }
}

async function accept(wrapper) {
  await wrapper.find('[data-testid="terms-agree"]').setValue(true)
  await wrapper.find('[data-testid="terms-accept"]').trigger('click')
  await flushPromises()
}

const noticeEl = (w) => w.find('[data-testid="terms-notice"]')
const noticePosts = () => api.post.mock.calls.filter(([url]) => url === NOTICE_URL)

beforeEach(() => {
  setActivePinia(createPinia())
  for (const f of [api.get, api.post, ax.post]) f.mockReset()
  const auth = useAuthStore()
  auth.user = { username: 'maya@example.com', email: 'maya@example.com', role: 'operator' }
  auth.isAuthenticated = true
  auth.token = 'tok'
  api.post.mockImplementation((url) => (url === ACCEPT_URL ? Promise.resolve({ data: { version: '2026-11' } }) : Promise.resolve({ data: { recorded: true } })))
})

describe('TermsAcceptance — the first sign-in notice', () => {
  it('shows a served notice under the terms as plain text, byte for byte', async () => {
    serve({ ...NOTICE })
    const { wrapper } = await mountAt()
    expect(noticeEl(wrapper).element.textContent).toBe(NOTICE.text)
    expect(noticeEl(wrapper).find('b').exists()).toBe(false)
  })

  it.each([
    ['none served', null],
    ['no private module (404)', refusal(404)],
    ['the gateway down (500)', refusal(500)],
    ['a network fault', new Error('offline')],
  ])('shows nothing and still accepts when %s', async (_, notice) => {
    serve(notice)
    const { wrapper, router } = await mountAt()
    expect(noticeEl(wrapper).exists()).toBe(false)
    await accept(wrapper)
    expect(noticePosts()).toHaveLength(0)
    expect(router.currentRoute.value.path).not.toBe('/terms')
  })

  it('the accept carries the shown notice and the time zone; no record call of its own', async () => {
    serve({ ...NOTICE })
    const { wrapper, router } = await mountAt()
    await accept(wrapper)
    expect(api.post.mock.calls.map(([url]) => url)).toEqual([ACCEPT_URL])
    const [, body, config] = api.post.mock.calls[0]
    expect(body).toEqual({ version: '2026-11', notice: { variant: 'region', version: 'n-fake-1', sha256: SHA } })
    expect(typeof config.headers['X-Time-Zone']).toBe('string')
    expect(noticePosts()).toHaveLength(0)
    expect(router.currentRoute.value.path).not.toBe('/terms')
  })

  it('no notice shown: the accept carries none', async () => {
    serve(null)
    const { wrapper } = await mountAt()
    await accept(wrapper)
    expect(api.post.mock.calls).toEqual([[ACCEPT_URL, { version: '2026-11' }]])
  })

  it('a refused terms accept makes no record call', async () => {
    serve({ ...NOTICE })
    api.post.mockImplementation(() => Promise.reject(refusal(500)))
    const { wrapper } = await mountAt()
    await accept(wrapper)
    expect(noticePosts()).toHaveLength(0)
    expect(api.post.mock.calls.map(([url]) => url)).toEqual([ACCEPT_URL])
  })
})
