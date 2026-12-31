// @vitest-environment jsdom
/**
 * ent#1697: the panel's header line when the instance's allowance is counted in
 * credits. Whole credits left and the day they reset; a trial with no reset shows
 * the end date its allowance carries, or says it ends when they are used when it
 * carries none; a trial ended on its days says so; nothing left shows the
 * instance's own notice. Opened, the line lists what the credits were spent on,
 * from the labels the instance sends, so a kind of spending the panel has never
 * heard of still shows. No money amount appears anywhere, nor the last turn's
 * cost. An allowance with no `credits` (an older instance) reads exactly as before.
 *
 * The panel is mounted and the status is read through the store, as on a page load.
 */
import { beforeEach, afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const ALLOWANCE = { plan: 'free', period_hours: 24, messages_left: 24, messages_limit: 25, builds_left: 1, builds_limit: 1, reached: null, resets_at: null }
const RESETS = '2027-02-03T12:00:00+00:00'
const day = (iso) => new Date(iso).toLocaleDateString(undefined, { day: 'numeric', month: 'short' })
const credits = (more = {}) => ({
  left: 4200.4,
  included: 10000,
  resets_at: RESETS,
  spent_by: [
    { meter: 'model', label: 'assistant and agent model use', spent: 3100 },
    { meter: 'agents', label: 'agents', spent: 2400, count: 3 },
    { meter: 'library_skills', label: 'skills from the library', spent: 300.2, count: 2 },
  ],
  last_turn: 987,
  ...more,
})

let status
vi.mock('@/api', () => {
  const respond = (url) => {
    if (url === '/api/enterprise/assistant/status') return { subscribing: false, ...status }
    if (url === '/api/agents') return []
    if (url === '/api/enterprise/onboarding/checklist') return {}
    return {}
  }
  const client = {
    get: vi.fn(async (url) => ({ data: respond(url) })),
    post: vi.fn(async (url) => ({ data: respond(url) })),
    put: vi.fn(async (url) => ({ data: respond(url) })),
    delete: vi.fn(async (url) => ({ data: respond(url) })),
  }
  return { default: client }
})
vi.mock('vue-router', () => ({ useRoute: () => ({ path: '/', params: {}, query: {} }), useRouter: () => ({ push: async () => {} }) }))
vi.mock('@/stores/agents', () => ({ useAgentsStore: () => ({ fetchAgents: async () => {} }) }))

import AssistantWidget from '@/components/assistant/AssistantWidget.vue'
import { useAssistantStore } from '@/stores/assistant'

describe('the credits line (ent#1697)', () => {
  let wrapper

  const show = async (allowance, plan = 'free') => {
    status = { available: true, contacted: true, reachable: true, plan, email: null, allowance, trial_terms: { version: 't0', url: '', accepted: 't0' }, profile_known: true }
    await useAssistantStore().loadStatus()
    await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
    await flushPromises()
  }
  const plan = () => wrapper.get('[data-testid="assistant-plan"]').text()
  const openSpent = async () => {
    await wrapper.get('[data-testid="assistant-plan"]').trigger('click')
    await flushPromises()
    return wrapper.get('[data-testid="assistant-credits-spent"]')
  }

  beforeEach(() => {
    // The panel reads the status as it mounts: start each test from an instance not yet contacted.
    status = { available: true, contacted: false }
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

  it('an allowance with no credits reads exactly as before', async () => {
    await show(ALLOWANCE)
    expect(plan()).toBe('Free · 24 messages left today')
    expect(wrapper.find('[data-testid="assistant-credits-spent"]').exists()).toBe(false)
  })

  it('says the whole credits left and the day they reset', async () => {
    await show({ ...ALLOWANCE, credits: credits() })
    expect(plan()).toBe(`4,200 credits left · resets ${day(RESETS)}`)
  })

  it('never shows the last turn, a money amount, or a count of messages', async () => {
    await show({ ...ALLOWANCE, credits: credits() })
    await openSpent()
    const text = wrapper.text()
    expect(text).not.toContain('987')
    expect(text).not.toContain('$')
    expect(wrapper.html()).not.toContain('$')
    expect(plan()).not.toContain('message')
  })

  it('opened, lists what the credits were spent on, in the words the instance sent', async () => {
    await show({ ...ALLOWANCE, credits: credits() })
    expect(wrapper.find('[data-testid="assistant-credits-spent"]').exists()).toBe(false)
    const spent = await openSpent()
    expect(spent.text()).toContain('Spent so far')
    expect(spent.findAll('li').map((li) => li.text())).toEqual([
      '3,100 on assistant and agent model use',
      '2,400 on 3 agents',
      '300 on 2 skills from the library',
    ])
  })

  it('a kind of spending the panel has never heard of still shows', async () => {
    await show({ ...ALLOWANCE, credits: credits({ spent_by: [{ meter: 'voice_minutes_x', label: 'minutes on the phone', spent: 75, count: 40 }] }) })
    const spent = await openSpent()
    expect(spent.findAll('li').map((li) => li.text())).toEqual(['75 on 40 minutes on the phone'])
  })

  it('nothing spent yet: the line is not a button and opens nothing', async () => {
    await show({ ...ALLOWANCE, credits: credits({ spent_by: [] }) })
    await wrapper.get('[data-testid="assistant-plan"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="assistant-credits-spent"]').exists()).toBe(false)
  })

  it('a trial with no reset and no end date says it ends when the credits are used', async () => {
    await show({ ...ALLOWANCE, credits: credits({ resets_at: null }) })
    expect(plan()).toBe('4,200 trial credits left; the trial ends when they are used')
  })

  it('a trial whose allowance still carries an end date shows that date', async () => {
    const ends = '2027-01-09T12:00:00+00:00'
    await show({ ...ALLOWANCE, days_left: 4, trial_ends_at: ends, credits: credits({ resets_at: null }) })
    expect(plan()).toBe(`4,200 trial credits left · until ${day(ends)}`)
    expect(plan()).not.toContain('ends when they are used')
  })

  it('a trial ended on its days says so, never credits left', async () => {
    const ends = '2027-01-09T12:00:00+00:00'
    await show({ ...ALLOWANCE, reached: 'days', days_left: 0, trial_ends_at: ends, credits: credits({ resets_at: null }) })
    expect(plan()).toBe(`Free trial ended on ${day(ends)}`)
    expect(plan()).not.toContain('credits left')
    expect(wrapper.get('[data-testid="assistant-limit"]').text()).toContain('Your free trial has ended.')
  })

  it('one credit left is said in the singular', async () => {
    await show({ ...ALLOWANCE, credits: credits({ left: 1 }) })
    expect(plan()).toBe(`1 credit left · resets ${day(RESETS)}`)
    status.allowance = { ...ALLOWANCE, credits: credits({ left: 1, resets_at: null }) }
    await useAssistantStore().loadStatus()
    await flushPromises()
    expect(plan()).toBe('1 trial credit left; the trial ends when they are used')
  })

  it('two spent-on rows that read the same both show, and keep showing as the list changes', async () => {
    const same = { meter: 'model', label: 'model use', spent: 10 }
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    const agents = { meter: 'agents', label: 'agents', spent: 5 }
    await show({ ...ALLOWANCE, credits: credits({ spent_by: [same, { ...same, meter: 'model_b' }, agents] }) })
    await openSpent()
    // The next read moves a row to the front: the list is patched, not drawn afresh.
    status.allowance = { ...ALLOWANCE, credits: credits({ spent_by: [agents, same, { ...same, meter: 'model_b' }] }) }
    await useAssistantStore().loadStatus()
    await flushPromises()
    const rows = wrapper.get('[data-testid="assistant-credits-spent"]').findAll('li').map((li) => li.text())
    expect(rows).toEqual(['5 on agents', '10 on model use', '10 on model use'])
    expect(warn.mock.calls.flat().join(' ')).not.toMatch(/Duplicate keys/)
    warn.mockRestore()
  })

  it('the line names the list it opens', async () => {
    await show({ ...ALLOWANCE, credits: credits() })
    const button = wrapper.get('[data-testid="assistant-plan"]')
    const spent = await openSpent()
    expect(button.attributes('aria-controls')).toBeTruthy()
    expect(button.attributes('aria-controls')).toBe(spent.attributes('id'))
    expect(button.attributes('aria-expanded')).toBe('true')
  })

  it('on a plan the line names the plan and the credits (ent#1876)', async () => {
    await show({ ...ALLOWANCE, plan: 'grow', credits: credits() }, 'grow')
    expect(plan()).toBe(`Grow · 4,200 credits left · resets ${day(RESETS)}`)
  })

  describe('nothing left', () => {
    const NOTICE = 'Your trial credits are used.'

    it('the header and the limit say the instance\'s own notice, not an error', async () => {
      await show({ ...ALLOWANCE, reached: 'credits', notice: NOTICE, credits: credits({ left: 0, resets_at: null }) })
      expect(plan()).toBe(NOTICE)
      const limit = wrapper.get('[data-testid="assistant-limit"]')
      expect(limit.text()).toContain(NOTICE)
      expect(limit.text()).not.toContain('comes back')
      expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    })

    it('with a reset, the limit says when they come back', async () => {
      const notice = "You've used this period's credits."
      const soon = new Date(Date.now() + 5 * 3600000).toISOString()
      await show({ ...ALLOWANCE, reached: 'credits', notice, credits: credits({ left: 0, resets_at: soon }) })
      expect(plan()).toBe(notice)
      expect(wrapper.get('[data-testid="assistant-limit"]').text()).toContain('It comes back in about 5 hours')
    })

    it('a trial with no notice of its own: the limit says the trial credits are used', async () => {
      await show({ ...ALLOWANCE, reached: 'credits', credits: credits({ left: 0, resets_at: null }) })
      expect(wrapper.get('[data-testid="assistant-limit"]').text()).toContain('Your trial credits are used.')
    })

    it('a period with no notice of its own: the limit says this period\'s credits are used', async () => {
      const soon = new Date(Date.now() + 5 * 3600000).toISOString()
      await show({ ...ALLOWANCE, reached: 'credits', credits: credits({ left: 0, resets_at: soon }) })
      const limit = wrapper.get('[data-testid="assistant-limit"]').text()
      expect(limit).toContain("You've used this period's credits.")
      expect(limit).toContain('It comes back in about 5 hours')
    })

    it('with no notice of its own, says plainly that none are left', async () => {
      await show({ ...ALLOWANCE, credits: credits({ left: 0 }) })
      expect(plan()).toBe(`No credits left · resets ${day(RESETS)}`)
    })
  })
})
