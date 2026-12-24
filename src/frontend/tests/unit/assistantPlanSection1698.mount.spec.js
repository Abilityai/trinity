// @vitest-environment jsdom
/**
 * trinity-enterprise#1698 (panel): the plan section. The plan badge opens it in
 * the account area, whether or not a plan is offered; with no paid plan yet (a
 * payment still going through, or a plan that has ended) a "Your plan" entry
 * opens it instead. Each state says one line
 * and offers exactly its buttons; Trinity's notice and its cancel words are shown
 * exactly as sent; the card and invoices page opens in a new tab, or as a link
 * when the pop-up is blocked; cancelling asks first. No vendor name and no figure
 * comes from the panel's own words.
 *
 * The panel is mounted and every read goes through the store, as on a page load.
 */
import { beforeEach, afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const MESSAGES = { period_hours: 24, messages_left: 24, messages_limit: 25, builds_left: 1, builds_limit: 1, reached: null, resets_at: null }
const NEXT = '2027-01-24T00:00:00+00:00'
const day = (iso) => new Date(iso).toLocaleDateString(undefined, { day: 'numeric', month: 'short' })
const PAGE = 'https://pay.example/session/abc'
const CANCEL_WORDS = 'An invented sentence naming the day the plan ends.'

let status
let posted
let manageAnswer
let refuse
let cancelText
// The browser's own rule: window.open with the noopener feature returns null even
// when the tab opened, so a null answer says nothing about a blocked pop-up there.
let popUpsBlocked
let opened
const browserOpen = vi.fn((url, target, features) => {
  if (popUpsBlocked || /noopener/.test(String(features || ''))) return null
  opened = { opener: window }
  return opened
})
vi.mock('@/api', () => {
  const respond = (url) => {
    if (url === '/api/enterprise/assistant/status') return { ...status }
    if (url === '/api/enterprise/assistant/subscription/manage') return manageAnswer
    if (url === '/api/enterprise/assistant/subscription/cancel') {
      return { cancel_at: NEXT, gold_minimum: false, text: cancelText, ...status, subscription: { ...status.subscription, status: 'cancelling', cancel_at: NEXT } }
    }
    if (url === '/api/agents') return []
    if (url === '/api/enterprise/onboarding/checklist') return {}
    return {}
  }
  const client = {
    get: vi.fn(async (url) => ({ data: respond(url) })),
    post: vi.fn(async (url, body) => {
      posted.push({ url, body })
      if (refuse) throw { response: { status: 409, data: { detail: refuse } } }
      return { data: respond(url) }
    }),
    put: vi.fn(async (url) => ({ data: respond(url) })),
    delete: vi.fn(async (url) => ({ data: respond(url) })),
  }
  return { default: client }
})
vi.mock('vue-router', () => ({ useRoute: () => ({ path: '/', params: {}, query: {} }), useRouter: () => ({ push: async () => {} }) }))
vi.mock('@/stores/agents', () => ({ useAgentsStore: () => ({ fetchAgents: async () => {} }) }))

import AssistantWidget from '@/components/assistant/AssistantWidget.vue'
import { useAssistantStore } from '@/stores/assistant'

const sub = (more = {}) => ({ plan: 'grow', status: 'active', next_payment_at: NEXT, cancel_at: null, gold_support: false, can_manage: true, notice: null, ...more })
const base = (more = {}) => ({
  available: true, contacted: true, reachable: true, plan: 'grow', billing: 'paid', email: null, allowance: { ...MESSAGES },
  trial_terms: { version: 't0', url: '', accepted: 't0' }, profile_known: true, subscribing: false, plan_offered: null, subscription: sub(), ...more,
})

describe('the plan section (ent#1698)', () => {
  let wrapper
  const q = (id) => wrapper.find(`[data-testid="${id}"]`)

  const openPlan = async (s) => {
    status = s
    await useAssistantStore().loadStatus()
    if (!q('assistant-plan-badge').exists() && !q('assistant-plan-open').exists()) await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
    await flushPromises()
    const entry = q('assistant-plan-badge').exists() ? 'assistant-plan-badge' : 'assistant-plan-open'
    await wrapper.get(`[data-testid="${entry}"]`).trigger('click')
    await flushPromises()
  }
  const buttons = () => ['assistant-plan-manage', 'assistant-plan-cancel'].filter((id) => q(id).exists())

  beforeEach(() => {
    posted = []
    refuse = null
    manageAnswer = { url: PAGE }
    cancelText = CANCEL_WORDS
    popUpsBlocked = false
    opened = null
    browserOpen.mockClear()
    window.open = browserOpen
    localStorage.clear()
    sessionStorage.clear()
    setActivePinia(createPinia())
    status = { available: true, contacted: false }
    wrapper = mount(AssistantWidget, {
      attachTo: document.body,
      global: { stubs: {
        ChatBubble: { props: ['role', 'content'], template: '<div class="bubble">{{ content }}</div>' },
        HelpChatWidget: { template: '<div></div>' },
      } },
    })
  })

  afterEach(() => wrapper.unmount())

  it.each([
    ['given', base({ billing: 'given', subscription: null }), 'Grow — given to this instance by Trinity.', []],
    ['pending', base({ plan: null, subscription: sub({ status: 'pending', can_manage: false }) }), 'Grow starts once your payment goes through.', []],
    ['active', base(), `Grow. Next payment on ${day(NEXT)}.`, ['assistant-plan-manage', 'assistant-plan-cancel']],
    ['past_due', base({ subscription: sub({ status: 'past_due' }) }), "Your last payment didn't go through. Grow is kept for now.", ['assistant-plan-manage', 'assistant-plan-cancel']],
    ['cancelling', base({ subscription: sub({ status: 'cancelling', cancel_at: NEXT }) }), `Grow ends on ${day(NEXT)}.`, ['assistant-plan-manage']],
    ['ended', base({ plan: null, subscription: sub({ status: 'ended', can_manage: false }) }), 'Your Grow plan has ended.', []],
  ])('%s: its line and exactly its buttons', async (_state, s, line, shown) => {
    await openPlan(s)
    expect(wrapper.get('[data-testid="assistant-plan-line"]').text()).toBe(line)
    expect(buttons()).toEqual(shown)
  })

  it('given: no card page and no cancel, even when the status says it can manage', async () => {
    await openPlan(base({ billing: 'given', subscription: sub({ can_manage: true }) }))
    expect(buttons()).toEqual([])
  })

  it('active but not manageable: neither button', async () => {
    await openPlan(base({ subscription: sub({ can_manage: false }) }))
    expect(buttons()).toEqual([])
  })

  it.each(['started', 'renewed', 'payment_failed', 'cancelled', 'refunded'])('a %s notice is shown exactly as sent', async (kind) => {
    const text = `An invented sentence for ${kind}.`
    await openPlan(base({ subscription: sub({ notice: { kind, text, at: NEXT } }) }))
    expect(wrapper.get('[data-testid="assistant-plan-notice"]').text()).toBe(text)
  })

  it('the card and invoices page opens in a new tab, with no body sent', async () => {
    await openPlan(base())
    await wrapper.get('[data-testid="assistant-plan-manage"]').trigger('click')
    await flushPromises()
    expect(posted).toEqual([{ url: '/api/enterprise/assistant/subscription/manage', body: undefined }])
    expect(browserOpen).toHaveBeenCalledTimes(1)
    expect(browserOpen.mock.calls[0].slice(0, 2)).toEqual([PAGE, '_blank'])
    // The new tab cannot reach back into this one.
    expect(opened.opener).toBe(null)
    expect(q('assistant-plan-manage-link').exists()).toBe(false)
  })

  it('a blocked pop-up leaves the page as a link', async () => {
    popUpsBlocked = true
    await openPlan(base())
    await wrapper.get('[data-testid="assistant-plan-manage"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="assistant-plan-manage-link"]').attributes('href')).toBe(PAGE)
  })

  it('cancel asks first, then shows Trinity\'s words as sent and reads the status again', async () => {
    await openPlan(base())
    await wrapper.get('[data-testid="assistant-plan-cancel"]').trigger('click')
    await flushPromises()
    expect(posted).toEqual([])
    expect(wrapper.get('[data-testid="assistant-plan-confirm"]').text()).toContain('Cancel Grow?')
    status = base({ subscription: sub({ status: 'cancelling', cancel_at: NEXT }) })
    await wrapper.get('[data-testid="assistant-plan-cancel-confirm"]').trigger('click')
    await flushPromises()
    expect(posted).toEqual([{ url: '/api/enterprise/assistant/subscription/cancel', body: undefined }])
    expect(wrapper.get('[data-testid="assistant-plan-cancelled"]').text()).toBe(CANCEL_WORDS)
    expect(wrapper.get('[data-testid="assistant-plan-line"]').text()).toBe(`Grow ends on ${day(NEXT)}.`)
    expect(buttons()).toEqual(['assistant-plan-manage'])
  })

  it('Keep it posts nothing', async () => {
    await openPlan(base())
    await wrapper.get('[data-testid="assistant-plan-cancel"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="assistant-plan-keep"]').trigger('click')
    await flushPromises()
    expect(posted).toEqual([])
    expect(q('assistant-plan-confirm').exists()).toBe(false)
  })

  it.each([
    [{ code: 'no_subscription', message: 'gateway words' }, 'no subscription to change'],
    [{ code: 'billing_not_wired', message: 'gateway words' }, "Payments aren't set up"],
    [{ code: 'payment_provider_unavailable', message: 'gateway words' }, "couldn't be reached"],
    [{ code: 'subscription_admin_only', admin: 'a•••@example.com', message: 'gateway words' }, "Only this instance's admin (a•••@example.com)"],
  ])('refusal %o is worded by code', async (detail, phrase) => {
    await openPlan(base())
    refuse = detail
    await wrapper.get('[data-testid="assistant-plan-manage"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="assistant-account"]').text()).toContain(phrase)
  })

  it('no figure in any state the panel words', async () => {
    const states = [
      base({ billing: 'given', subscription: null }), base({ plan: null, subscription: sub({ status: 'pending' }) }), base(),
      base({ subscription: sub({ status: 'past_due' }) }), base({ subscription: sub({ status: 'cancelling', cancel_at: NEXT }) }),
      base({ plan: null, subscription: sub({ status: 'ended' }) }),
    ]
    for (const s of states) {
      await openPlan(s)
      const text = wrapper.get('[data-testid="assistant-plan-section"]').text().replace(day(NEXT), '')
      expect(text).not.toMatch(/\$|€|£|\d/)
    }
  })

  it('the plan section opens with nothing offered to subscribe to', async () => {
    await openPlan(base({ subscribing: false, plan_offered: null }))
    expect(useAssistantStore().subscribing).toBe(false)
    expect(q('assistant-plan-section').exists()).toBe(true)
    expect(wrapper.get('[data-testid="assistant-account"]').text()).toContain('Your plan')
  })

  it.each([
    ['pending', 'Grow starts once your payment goes through.'],
    ['ended', 'Your Grow plan has ended.'],
  ])('%s with no paid plan: no badge, and a Your plan entry opens the section', async (state, line) => {
    status = base({ plan: null, subscription: sub({ status: state, can_manage: false }) })
    await useAssistantStore().loadStatus()
    await q('assistant-launcher').trigger('click')
    await flushPromises()
    expect(q('assistant-plan-badge').exists()).toBe(false)
    await wrapper.get('[data-testid="assistant-plan-open"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="assistant-plan-line"]').text()).toBe(line)
  })

  it('no Your plan entry when there is a badge, or nothing to show', async () => {
    await openPlan(base())
    expect(q('assistant-plan-open').exists()).toBe(false)
    status = base({ plan: null, billing: 'paid', subscription: null })
    await useAssistantStore().loadStatus()
    await flushPromises()
    expect(q('assistant-plan-open').exists()).toBe(false)
  })

  it('the header button reads Close on the plan step, beside Cancel plan', async () => {
    await openPlan(base())
    expect(wrapper.get('[data-testid="assistant-account-close"]').text()).toBe('Close')
    await wrapper.get('[data-testid="assistant-account-close"]').trigger('click')
    await flushPromises()
    expect(q('assistant-plan-section').exists()).toBe(false)
  })

  it('a cancel answer with no words of its own still says it is cancelled', async () => {
    cancelText = ''
    await openPlan(base())
    await wrapper.get('[data-testid="assistant-plan-cancel"]').trigger('click')
    await flushPromises()
    status = base({ subscription: sub({ status: 'cancelling', cancel_at: NEXT }) })
    await wrapper.get('[data-testid="assistant-plan-cancel-confirm"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="assistant-plan-cancelled"]').text()).toBe('Cancelled.')
  })

  it.each([
    [{ code: 'register_first', message: 'gateway words' }, 'before the plan can be changed or cancelled'],
    [{ code: 'subscription_admin_only', admin: 'a•••@example.com', message: 'gateway words' }, 'can change or cancel the plan'],
    [{ code: 'too_many_requests', message: 'instance words' }, 'Wait a minute, then try again'],
  ])('manage and cancel refusal %o talks about the plan, not subscribing', async (detail, phrase) => {
    for (const button of ['assistant-plan-manage', 'assistant-plan-cancel-confirm']) {
      await openPlan(base())
      if (button === 'assistant-plan-cancel-confirm') {
        await wrapper.get('[data-testid="assistant-plan-cancel"]').trigger('click')
        await flushPromises()
      }
      refuse = detail
      await wrapper.get(`[data-testid="${button}"]`).trigger('click')
      await flushPromises()
      const text = wrapper.get('[data-testid="assistant-account"]').text()
      expect(text).toContain(phrase)
      expect(text).not.toMatch(/subscribe/i)
      refuse = null
    }
  })
})
