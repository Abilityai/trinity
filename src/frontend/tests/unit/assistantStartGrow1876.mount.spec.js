// @vitest-environment jsdom
/**
 * trinity-enterprise#1876 (instance half): the panel knows the plans an
 * instance can be on, `start`, `grow` and a third, `scale`. On any of them it is subscribed, its header
 * names the plan and never the retired one nor a trial, and with no credits in
 * the allowance it is never called "Free". An instance with no plan shows the
 * notice the status sends. Subscribing is offered only for a plan the status
 * names (`plan_offered`), and the subscribe call sends that plan; with none
 * named, no subscribe control is shown at all. There is no plan picker.
 *
 * The panel is mounted and the status is read through the store, as on a page load.
 */
import { beforeEach, afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const MESSAGES = { period_hours: 24, messages_left: 24, messages_limit: 25, builds_left: 1, builds_limit: 1, reached: null, resets_at: null }
const RESETS = '2027-02-03T12:00:00+00:00'
const day = (iso) => new Date(iso).toLocaleDateString(undefined, { day: 'numeric', month: 'short' })
const credits = (more = {}) => ({ left: 4200.4, included: 10000, resets_at: RESETS, trial: false, spent_by: [], ...more })
const NO_PLAN = 'This instance has no plan yet, so the assistant can\'t take on work. To put this instance on one, write to us.'

let status
let posted
vi.mock('@/api', () => {
  const respond = (url) => {
    if (url === '/api/enterprise/assistant/status') return { subscribing: false, ...status }
    if (url === '/api/enterprise/assistant/subscription/start') return { plan: posted.at(-1)?.body?.plan || 'free', checkout_url: null }
    if (url === '/api/enterprise/assistant/subscription/confirm') return { plan: posted.at(-1)?.body?.plan || 'free', checkout_url: null }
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

describe('Start, Grow and Scale, and no plan (ent#1876)', () => {
  let wrapper

  const show = async (plan, allowance, more = {}) => {
    status = { available: true, contacted: true, reachable: true, plan, email: null, allowance, trial_terms: { version: 't0', url: '', accepted: 't0' }, profile_known: true, ...more }
    await useAssistantStore().loadStatus()
    if (!wrapper.find('[data-testid="assistant-plan"]').exists()) await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
    await flushPromises()
  }
  const line = () => wrapper.get('[data-testid="assistant-plan"]').text()
  const header = () => wrapper.get('header').text()

  beforeEach(() => {
    status = { available: true, contacted: false }
    posted = []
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

  afterEach(() => wrapper.unmount())

  describe.each([['start', 'Start'], ['grow', 'Grow'], ['scale', 'Scale']])('on %s', (plan, name) => {
    it('is subscribed, and the header names the plan', async () => {
      await show(plan, { ...MESSAGES, credits: credits() })
      expect(useAssistantStore().subscribed).toBe(true)
      expect(line()).toBe(`${name} · 4,200 credits left · resets ${day(RESETS)}`)
      expect(wrapper.get('[data-testid="assistant-plan-badge"]').text()).toBe(name)
      expect(header()).not.toMatch(/\bpro\b|trial/i)
    })

    it('with credits off it is the plan, never "Free"', async () => {
      await show(plan, { ...MESSAGES })
      expect(line()).toBe(name)
      await show(plan, null)
      expect(line()).toBe(name)
    })

    it('credits with no reset date are never called trial credits', async () => {
      await show(plan, { ...MESSAGES, credits: credits({ resets_at: null }) })
      expect(line()).toBe(`${name} · 4,200 credits left`)
    })

    it('used up, the limit names no trial and no retired plan', async () => {
      await show(plan, { ...MESSAGES, reached: 'credits', notice: "You've used this month's included credits.", credits: credits({ left: 0 }) },
        { subscribing: true, plan_offered: 'grow' })
      useAssistantStore().limit = { reached: 'credits', notice: "You've used this month's included credits.", credits: credits({ left: 0 }) }
      await flushPromises()
      const limit = wrapper.get('[data-testid="assistant-limit"]').text()
      expect(limit).not.toMatch(/\bpro\b|trial/i)
      expect(wrapper.find('[data-testid="assistant-upgrade"]').exists()).toBe(false)
    })
  })

  it.each(['free', 'pro', undefined, 'gold'])('plan %s is not subscribed', async (plan) => {
    await show(plan, { ...MESSAGES })
    expect(useAssistantStore().subscribed).toBe(false)
    expect(wrapper.find('[data-testid="assistant-plan-badge"]').exists()).toBe(false)
    expect(header()).not.toMatch(/\bpro\b/i)
  })

  describe('no plan', () => {
    it('the header shows the notice the status sends', async () => {
      await show('free', { ...MESSAGES, reached: 'credits', notice: NO_PLAN, credits: { left: 0, included: 0, trial: false, resets_at: null, spent_by: [], plan_needed: true } })
      expect(line()).toBe(NO_PLAN)
      expect(useAssistantStore().subscribed).toBe(false)
    })

    it('the limit box says the notice, or that there is no plan, never a trial', async () => {
      await show('free', { ...MESSAGES })
      const store = useAssistantStore()
      const block = { left: 0, included: 0, trial: false, resets_at: null, spent_by: [], plan_needed: true }
      store.limit = { reached: 'credits', notice: NO_PLAN, credits: block }
      await flushPromises()
      expect(wrapper.get('[data-testid="assistant-limit"]').text()).toContain(NO_PLAN)
      store.limit = { reached: 'credits', credits: block }
      await flushPromises()
      const limit = wrapper.get('[data-testid="assistant-limit"]').text()
      expect(limit).toContain('This instance has no plan yet.')
      expect(limit).not.toMatch(/trial/i)
    })

    it('with no notice it says there is no plan, never a trial', async () => {
      await show('free', { ...MESSAGES, reached: 'credits', credits: { left: 0, included: 0, trial: false, resets_at: null, spent_by: [], plan_needed: true } })
      expect(line()).toBe('No plan yet')
    })
  })

  describe('subscribing', () => {
    it('the switch on but no plan named: no subscribe control, nothing offered', async () => {
      await show('free', { ...MESSAGES }, { subscribing: true })
      const store = useAssistantStore()
      expect(store.subscribing).toBe(false)
      expect(store.offeredPlan).toBe('')
      store.limit = { reached: 'messages', messages_limit: 25, period_hours: 24 }
      await flushPromises()
      expect(wrapper.find('[data-testid="assistant-upgrade"]').exists()).toBe(false)
      expect(wrapper.text()).not.toMatch(/subscribe/i)
    })

    it.each(['pro', 'gold', '', 3])('a plan named %s is not one to offer', async (offered) => {
      await show('free', { ...MESSAGES }, { subscribing: true, plan_offered: offered })
      expect(useAssistantStore().subscribing).toBe(false)
    })

    it.each([['start', 'Start'], ['grow', 'Grow'], ['scale', 'Scale']])('a named plan (%s) is offered by name and sent with the start', async (offered, name) => {
      await show('free', { ...MESSAGES }, { subscribing: true, plan_offered: offered })
      const store = useAssistantStore()
      expect(store.subscribing).toBe(true)
      store.limit = { reached: 'messages', messages_limit: 25, period_hours: 24 }
      await flushPromises()
      const button = wrapper.get('[data-testid="assistant-upgrade"]')
      expect(button.text()).toBe(`Subscribe to ${name}`)
      expect(wrapper.text()).not.toMatch(/\bpro\b|trial/i)
      store.account = { ...store.account, step: 'subscribe' }
      await store.subscribe({ path: '/' })
      const start = posted.find((p) => p.url === '/api/enterprise/assistant/subscription/start')
      expect(start.body).toEqual({ plan: offered })
    })

    it.each(['grow', 'scale'])('the by-code confirm sends the named plan (%s) too', async (offered) => {
      await show('free', { ...MESSAGES }, { subscribing: true, plan_offered: offered })
      const store = useAssistantStore()
      store.account = { ...store.account, step: 'sub-code', ticked: true, subTerms: { version: 's1' } }
      await store.confirmSubscription('123456', { path: '/' })
      const confirm = posted.find((p) => p.url === '/api/enterprise/assistant/subscription/confirm')
      expect(confirm.body).toEqual({ code: '123456', accept: true, version: 's1', plan: offered })
    })
  })
})
