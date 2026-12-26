// @vitest-environment jsdom
/**
 * trinity-enterprise#1698 (panel): after a start that opens a payment page, the
 * panel never shows the instance as subscribed from the start answer. When the
 * person comes back to this tab it reads the status once; on a plan the
 * subscription is done and what was held is answered, otherwise it says plainly
 * that the plan has not started yet and offers to check again or to open the
 * payment page again. A failed payment's notice is shown exactly as Trinity sent it.
 *
 * The panel is mounted and every read goes through the store, as on a page load.
 */
import { beforeEach, afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const PAY = 'https://pay.example/checkout/abc'
const MESSAGES = { period_hours: 24, messages_left: 24, messages_limit: 25, builds_left: 1, builds_limit: 1, reached: null, resets_at: null }

let status
let statusReads
let posted
vi.mock('@/api', () => {
  const respond = (url) => {
    if (url === '/api/enterprise/assistant/status') { statusReads += 1; return { ...status } }
    // The gateway's start answer: the plan unchanged, even if a regression named the offered one.
    if (url === '/api/enterprise/assistant/subscription/start') return { plan: 'grow', checkout_url: PAY }
    if (url === '/api/agents') return []
    if (url === '/api/enterprise/onboarding/checklist') return {}
    return {}
  }
  const client = {
    get: vi.fn(async (url) => ({ data: respond(url) })),
    post: vi.fn(async (url, body) => { posted.push({ url, body }); return { data: respond(url) } }),
    put: vi.fn(async (url) => ({ data: respond(url) })),
    delete: vi.fn(async (url) => ({ data: respond(url) })),
  }
  return { default: client }
})
vi.mock('vue-router', () => ({ useRoute: () => ({ path: '/', params: {}, query: {} }), useRouter: () => ({ push: async () => {} }) }))
vi.mock('@/stores/agents', () => ({ useAgentsStore: () => ({ fetchAgents: async () => {} }) }))

import AssistantWidget from '@/components/assistant/AssistantWidget.vue'
import { useAssistantStore } from '@/stores/assistant'

const OFFERED = {
  available: true, contacted: true, reachable: true, plan: 'free', email: 'user@example.com',
  allowance: { ...MESSAGES }, trial_terms: { version: 't0', url: '', accepted: 't0' }, profile_known: true,
  subscribing: true, plan_offered: 'grow', subscription: null,
}

const setVisibility = (value) => Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => value })
const tabBack = async () => {
  setVisibility('visible')
  document.dispatchEvent(new Event('visibilitychange'))
  await flushPromises()
}

describe('back from the payment tab (ent#1698)', () => {
  let wrapper
  let opened

  const startPaying = async () => {
    const store = useAssistantStore()
    await store.loadStatus()
    if (!wrapper.find('[data-testid="assistant-account"]').exists()) await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
    store.account = { ...store.account, step: 'subscribe' }
    await flushPromises()
    await wrapper.get('[data-testid="assistant-subscribe"]').trigger('click')
    await flushPromises()
  }

  beforeEach(() => {
    status = { ...OFFERED }
    statusReads = 0
    posted = []
    opened = []
    window.open = vi.fn((url) => { opened.push(url); return {} })
    setVisibility('visible')
    localStorage.clear()
    sessionStorage.clear()
    setActivePinia(createPinia())
    wrapper = mount(AssistantWidget, {
      attachTo: document.body,
      global: { stubs: {
        ChatBubble: { props: ['role', 'content'], template: '<div class="bubble">{{ content }}</div>' },
        HelpChatWidget: { template: '<div></div>' },
      } },
    })
  })

  afterEach(() => { if (wrapper) wrapper.unmount() })

  it('a start with a payment page opens it in a new tab and shows no plan, even when the answer names one', async () => {
    await startPaying()
    expect(posted.at(-1)).toEqual({ url: '/api/enterprise/assistant/subscription/start', body: { plan: 'grow' } })
    expect(opened).toEqual([PAY])
    expect(wrapper.get('[data-testid="assistant-checkout"]').text()).toContain('Finish paying in the tab that opened')
    expect(wrapper.find('[data-testid="assistant-plan-badge"]').exists()).toBe(false)
  })

  it('back with no plan yet: says so, and offers Check again and the payment page again', async () => {
    await startPaying()
    await tabBack()
    expect(wrapper.get('[data-testid="assistant-checkout-waiting"]').text()).toContain("Your plan hasn't started yet")
    await wrapper.get('[data-testid="assistant-checkout-reopen"]').trigger('click')
    expect(opened).toEqual([PAY, PAY])
    const before = statusReads
    await wrapper.get('[data-testid="assistant-checkout-check"]').trigger('click')
    await flushPromises()
    expect(statusReads).toBe(before + 1)
    expect(wrapper.find('[data-testid="assistant-checkout-waiting"]').exists()).toBe(true)
  })

  it('back on a plan: the account step closes, the badge names it, and the held message is sent once', async () => {
    await startPaying()
    const store = useAssistantStore()
    store.held = 'Build me a research agent'
    store.send = vi.fn(async () => {})
    status = { ...OFFERED, plan: 'grow', plan_offered: null, subscription: { plan: 'grow', status: 'active', notice: null } }
    await tabBack()
    expect(store.account.step).toBe(null)
    expect(wrapper.find('[data-testid="assistant-account"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="assistant-plan-badge"]').text()).toBe('Grow')
    expect(store.send).toHaveBeenCalledTimes(1)
    expect(store.send.mock.calls[0][0]).toContain('Build me a research agent')
  })

  it('a focus and a visibility change together are one status read', async () => {
    await startPaying()
    const before = statusReads
    window.dispatchEvent(new Event('focus'))
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    expect(statusReads).toBe(before + 1)
  })

  it('a failed payment notice is shown exactly as sent', async () => {
    await startPaying()
    const words = 'An invented sentence about a payment that did not go through.'
    status = { ...OFFERED, subscription: { plan: 'grow', status: 'pending', notice: { kind: 'payment_failed', text: words, at: '2026-12-24T10:00:00Z' } } }
    await tabBack()
    expect(wrapper.get('[data-testid="assistant-payment-notice"]').text()).toBe(words)
  })

  it('no read once the panel is gone', async () => {
    await startPaying()
    wrapper.unmount()
    wrapper = null
    const before = statusReads
    await tabBack()
    window.dispatchEvent(new Event('focus'))
    await flushPromises()
    expect(statusReads).toBe(before)
  })

  it('outside a payment, coming back to the tab reads nothing', async () => {
    await useAssistantStore().loadStatus()
    const before = statusReads
    await tabBack()
    window.dispatchEvent(new Event('focus'))
    await flushPromises()
    expect(statusReads).toBe(before)
  })
})

describe('start refusals are worded by code (ent#1698)', () => {
  it.each([
    ['already_on_plan', 'already on a plan'],
    ['invalid_gold_support', "couldn't read that request"],
    ['payment_provider_unavailable', "payment page couldn't be reached"],
    ['start_in_progress', 'already being started'],
  ])('%s', async (code, phrase) => {
    setActivePinia(createPinia())
    const store = useAssistantStore()
    store.status = { ...OFFERED }
    const api = (await import('@/api')).default
    api.post.mockImplementationOnce(async () => { throw { response: { status: 409, data: { detail: { code, message: 'gateway words' } } } } })
    await store.subscribe(null)
    expect(store.account.error).toContain(phrase)
    expect(store.account.error).not.toBe('gateway words')
  })
})
