// @vitest-environment jsdom
/**
 * trinity-enterprise#1420 — the assistant offers to make a self-serve instance
 * private (since #1505 only when the person asks to connect their own agent), walks the person through it with a live line per step, and after
 * closing the instance carries a quiet mark; Settings reopens it.
 *
 * Mounted through the real AssistantWidget, PrivateAccessFlow, PrivateAccessMark
 * and the real stores; the instance's routes (which read the gateway's record,
 * Abilityai/trinity-gateway#52) are faked at the api seam.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const ALLOWANCE = { plan: 'free', period_hours: 24, messages_left: 20, messages_limit: 25, builds_left: 0, builds_limit: 1, reached: null, resets_at: null }
const OWN = 'bakery-scout'
const INVITE = 'https://login.tailscale.example/invite/ONE-TIME-SECRET'
const BASE = '/api/enterprise/assistant/private-access'
const calls = []
let leads        // status.leads_setup: a self-serve instance
let record       // what GET /private-access answers (null → 502)
let inUse
let refuse       // path → { status, code, message } the next POST to it is refused with
let turnCards    // the cards the gateway's next answer carries (ent#1505: it sends the private-access card)

const RECORD = (state, extra = {}) => ({ available: true, state, work: null, invitation: null, proof: null,
  agent_access: state === 'closed', reason: null, updated_at: '2026-11-28T10:00:00+00:00', ...extra })

vi.mock('@/api', () => {
  const respond = (method, url, body) => {
    calls.push({ method, url, body })
    if (url === '/api/enterprise/assistant/status') {
      return { available: true, contacted: true, reachable: true, plan: 'free', email: null, allowance: null,
        trial_terms: { version: 't0', url: '', accepted: 't0' }, profile_known: true, ...(leads ? { leads_setup: true } : {}) }
    }
    if (url === BASE && method === 'get') {
      if (record === null) throw Object.assign(new Error('down'), { response: { status: 502 } })
      return { ...record, in_use: inUse }
    }
    if (url.startsWith(BASE) && method === 'post') {
      const step = url.slice(BASE.length + 1)
      if (refuse?.[step]) {
        const r = refuse[step]
        throw Object.assign(new Error('refused'), { response: { status: r.status, data: { detail: { code: r.code, message: r.message } } } })
      }
      if (step === 'invitation') {
        record = { ...record, invitation: 'read' }
        return { invitation_url: INVITE }
      }
      const next = { ask: 'asked', check: 'proven', close: 'closing', reopen: 'reopening', 'stay-public': 'not_asked' }[step]
      record = RECORD(next, { ...(record?.method ? { method: record.method } : {}),   // the gateway's answer keeps its method
        ...(step === 'check' ? { invitation: 'read', proof: { method: 'tailnet_address', at: 't' } } : {}) })
      return record
    }
    if (url === '/api/onboarding/first-run') return { first_run: false, seeded_agents: [], own_agent_count: 1, brain_agent: null, core_agents: [] }
    if (url === '/api/onboarding/brain') return { agent: null, state: 'absent' }
    if (url === '/api/enterprise/assistant/turn' || url === '/api/enterprise/assistant/turn/continue') {
      return { status: 'final', conversation_id: 'c1', text: 'Thanks.', cards: turnCards, allowance: ALLOWANCE }
    }
    if (url === `/api/enterprise/assistant/runs/${OWN}/exec-own-1`) return { status: 'success', ended: true, ok: true }
    if (url === '/api/agents') return [{ name: 'trinity-system', status: 'running', is_system: true }, { name: OWN, status: 'running' }]
    if (url === '/api/agents/autonomy-status') return {}
    return {}
  }
  const call = (method) => vi.fn(async (url, a) => ({ status: 200, data: respond(method, url, method === 'get' ? undefined : a) }))
  return { default: { get: call('get'), post: call('post'), put: call('put'), delete: call('delete') } }
})
vi.mock('vue-router', async () => {
  const { reactive } = await import('vue')
  const route = reactive({ path: '/', params: {}, query: {} })
  return { useRoute: () => route, useRouter: () => ({ push: async () => {} }), __route: route }
})
vi.mock('@/stores/agents', () => ({ useAgentsStore: () => ({ fetchAgents: async () => {} }) }))

import AssistantWidget from '@/components/assistant/AssistantWidget.vue'
import PrivateAccessFlow from '@/components/privateAccess/PrivateAccessFlow.vue'
import PrivateAccessMark from '@/components/privateAccess/PrivateAccessMark.vue'
import PrivateAccessPanel from '@/components/privateAccess/PrivateAccessPanel.vue'
import { useAssistantStore } from '@/stores/assistant'
import { usePrivateAccessStore } from '@/stores/privateAccess'
import { useFirstRunStore } from '@/stores/firstRun'
import { PRIVATE_OFFER_KEY } from '@/utils/privateAccess'

const RouterLink = { props: ['to'], template: '<a :href="String(to)"><slot /></a>' }
const posted = (path) => calls.filter((c) => c.method === 'post' && c.url === `${BASE}/${path}`)
const reads = () => calls.filter((c) => c.method === 'get' && c.url === BASE).length
const button = (w, id) => w.find(`[data-testid="${id}"]`)

beforeEach(() => {
  vi.useFakeTimers()
  setActivePinia(createPinia())
  localStorage.clear()
  sessionStorage.clear()
  calls.length = 0
  leads = true
  record = RECORD('not_asked')
  inUse = []
  refuse = {}
  turnCards = []
})
afterEach(() => {
  vi.useRealTimers()
})

describe('the offer in the assistant (when the person asks to connect their own agent, ent#1505)', () => {
  let wrapper
  let store
  const firstResult = async () => {
    store.messages.push({ id: 'm-run', role: 'assistant', content: '', cards: [{
      id: 'c-run', card: { action: 'run', agent: OWN, execution_id: 'exec-own-1', title: 'its first task' },
      label: 'Running', note: '', state: 'making', reason: '', progress: '', picked: '', since: Date.now(), fraction: null,
    }] })
    const following = store.followRun('m-run', 'c-run', { path: '/' })
    await vi.runAllTimersAsync()
    await following
    await flushPromises()
  }
  // The person asks; the gateway's answer carries the card (Abilityai/trinity-gateway, offer_private_access).
  const asksForIt = async (cards = [{ action: 'private-access' }]) => {
    turnCards = cards
    await store.send('I want to connect my own agent to this instance', { path: '/' })
    await flushPromises()
  }
  const offerCards = () => wrapper.findAll('[data-testid="assistant-card"]').filter((c) => c.text().includes('Make this instance private'))

  beforeEach(async () => {
    wrapper = mount(AssistantWidget, { attachTo: document.body, global: { stubs: { HelpChatWidget: { template: '<div />' } } } })
    store = useAssistantStore()
    await useFirstRunStore().fetchState(true)
    await store.refreshFleet()
    await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
    await flushPromises()
  })
  afterEach(() => wrapper.unmount())

  it('is never offered after the first result: nothing shown, the record not even read', async () => {
    await firstResult()
    expect(offerCards()).toHaveLength(0)
    expect(reads()).toBe(0)
    expect(localStorage.getItem(PRIVATE_OFFER_KEY)).toBeNull()
  })

  it('a person who asks gets the card at once, with what closing stops and no "Recommended"', async () => {
    await asksForIt()
    expect(offerCards()).toHaveLength(1)
    const card = offerCards()[0]
    expect(card.findAll('[data-testid="private-access-costs"] li')).toHaveLength(3)
    expect(card.text()).toContain('Slack, Telegram and WhatsApp')
    expect(card.text()).toContain('your own agent')
    expect(card.text()).not.toContain('Recommended')
  })

  it('a card that carries anything the model wrote is dropped', async () => {
    await asksForIt([{ action: 'private-access', url: 'https://elsewhere.example' }])
    expect(offerCards()).toHaveLength(0)
  })

  it('warns first when a chat connection, webhook or public link is in use', async () => {
    inUse = [{ kind: 'chat', count: 1 }, { kind: 'webhooks', count: 2 }]
    await asksForIt()
    expect(offerCards()[0].get('[data-testid="private-access-in-use"]').text())
      .toBe('In use here now: 1 chat connection and 2 webhooks. They stop working when the public door closes.')
  })

  it('a no is kept and changes nothing', async () => {
    await asksForIt()
    await button(offerCards()[0], 'private-access-decline').trigger('click')
    await flushPromises()
    expect(localStorage.getItem(PRIVATE_OFFER_KEY)).toBe('declined')
    expect(calls.filter((c) => c.method === 'post' && c.url.startsWith(BASE))).toEqual([])
    expect(offerCards()[0].find('[data-testid="private-access"]').exists()).toBe(false)
  })

  it('once the door is closed, the same card goes on to connecting their own agent', async () => {
    await asksForIt()
    record = RECORD('closed')
    await usePrivateAccessStore().load()
    await flushPromises()
    expect(offerCards()[0].find('[data-testid="private-access-own-agent"]').exists()).toBe(true)
  })

  // trinity-enterprise#1505 (validation of #4933): a card whose record cannot be shown says why and what to do.
  it('on a host without the switch the card says why and what to do, never an empty card', async () => {
    record = { ...RECORD('not_asked'), method: 'own_tailnet', available: false, switch: null, switch_missing: true }
    await asksForIt()
    const card = offerCards()[0]
    const words = card.get('[data-testid="private-access-unavailable"]').text()
    expect(words).toContain('not set up to join your own Tailscale network')
    expect(words).toContain('Nothing changed')
    expect(words).toContain('report a problem')
    expect(card.find('[data-testid="private-access-ask"]').exists()).toBe(false)
  })

  it('where private access is not offered at all the card says so, never an empty card', async () => {
    record = { available: false, state: null }
    await asksForIt()
    expect(offerCards()[0].get('[data-testid="private-access-unavailable"]').text())
      .toContain('Private access is not offered on this instance right now')
  })

  // trinity-enterprise#1510: the line the page tells the assistant is shown to the person as a note (its first
  // sentence). That sentence is for the person; the narration meant for the model never shows.
  it('asking shows the person a short note, never the narration meant for the assistant', async () => {
    await asksForIt()
    await button(offerCards()[0], 'private-access-ask').trigger('click')
    await vi.runAllTimersAsync()
    await flushPromises()
    const notes = wrapper.findAll('[data-testid="assistant-note"]').map((n) => n.text())
    expect(notes).toContain('Asked: make this instance private.')
    expect(notes.join(' ')).not.toContain('The person asked')
    expect(notes.join(' ')).not.toContain('walks them through')
  })

  // trinity-enterprise#1510: on the own-tailnet method the person opens a sign-in link, not an invitation, and the
  // assistant says what it is told.
  it.each([
    ['own_tailnet', 'Tailscale sign-in link', 'invitation'],
    [undefined, 'invitation', 'sign-in link'],
  ])('the assistant is told what the person opens on the %s method', async (method, says, never) => {
    record = { ...RECORD('not_asked'), ...(method ? { method } : {}) }
    await asksForIt()
    await button(offerCards()[0], 'private-access-ask').trigger('click')
    await vi.runAllTimersAsync()
    await flushPromises()
    const told = calls.filter((c) => c.url.includes('/turn')).map((c) => c.body?.message || '').filter((m) => m.startsWith('Asked: make'))
    expect(told).toHaveLength(1)
    expect(told[0]).toContain(says)
    expect(told[0]).not.toContain(never)
  })

  it('the invitation never enters the conversation or anything kept', async () => {
    await asksForIt()
    await button(offerCards()[0], 'private-access-ask').trigger('click')
    await flushPromises()
    record = RECORD('invited', { invitation: 'ready' })
    await usePrivateAccessStore().load()
    await flushPromises()
    await button(wrapper, 'private-access-show-invitation').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="private-access-invitation"] a').attributes('href')).toBe(INVITE)
    await vi.runAllTimersAsync()
    const everything = JSON.stringify([...Object.keys(localStorage).map((k) => localStorage.getItem(k)),
      ...Object.keys(sessionStorage).map((k) => sessionStorage.getItem(k)), store.messages,
      calls.filter((c) => c.url.includes('/turn')).map((c) => c.body)])
    expect(everything).not.toContain('ONE-TIME-SECRET')
  })
})

describe('the steps, read from the record', () => {
  const flow = async (props = {}) => {
    const w = mount(PrivateAccessFlow, { props, attachTo: document.body })
    await flushPromises()
    return w
  }
  const status = (w, key) => w.get(`[data-testid="private-access-step-${key}"]`).attributes('data-status')

  it('the close button is unavailable until the check has passed', async () => {
    record = RECORD('invited', { invitation: 'ready' })
    const w = await flow()
    expect(button(w, 'private-access-close').attributes('disabled')).toBeDefined()
    await button(w, 'private-access-close').trigger('click')
    expect(posted('close')).toHaveLength(0)

    await button(w, 'private-access-check').trigger('click')
    await flushPromises()
    expect(posted('check')).toHaveLength(1)
    expect(status(w, 'check')).toBe('done')
    expect(button(w, 'private-access-close').attributes('disabled')).toBeUndefined()
    await button(w, 'private-access-close').trigger('click')
    await flushPromises()
    expect(posted('close')).toHaveLength(1)
    expect(status(w, 'close')).toBe('waiting')
    w.unmount()
  })

  it('a check from outside Tailscale says so by name, and closing stays unavailable', async () => {
    record = RECORD('invited', { invitation: 'read' })
    refuse = { check: { status: 409, code: 'not_over_tailscale', message: 'This browser did not reach the instance over Tailscale.' } }
    const w = await flow()
    await button(w, 'private-access-check').trigger('click')
    await flushPromises()
    expect(w.get('[data-testid="inline-error"]').text()).toContain('did not reach the instance over Tailscale')
    expect(button(w, 'private-access-close').attributes('disabled')).toBeDefined()
    w.unmount()
  })

  it('each step stands where the record says', async () => {
    record = RECORD('asked')
    const w = await flow()
    expect(['install', 'invitation', 'check', 'close'].map((k) => status(w, k))).toEqual(['current', 'waiting', 'todo', 'todo'])
    record = RECORD('proven', { invitation: 'read' })
    await usePrivateAccessStore().load()
    await flushPromises()
    expect(['install', 'invitation', 'check', 'close'].map((k) => status(w, k))).toEqual(['done', 'done', 'done', 'current'])
    w.unmount()
  })

  it('follows the pool while it works and stops when the record settles', async () => {
    record = RECORD('proven', { invitation: 'read' })
    const w = await flow()
    await button(w, 'private-access-close').trigger('click')
    await flushPromises()
    const before = reads()
    record = RECORD('closed')
    await vi.advanceTimersByTimeAsync(5000)
    await flushPromises()
    expect(reads()).toBe(before + 1)
    expect(w.find('[data-testid="private-access-mark"]').text()).toBe('Private: Tailscale only')
    await vi.advanceTimersByTimeAsync(30000)
    expect(reads()).toBe(before + 1)
    w.unmount()
  })

  it('a failed pool step says what did not finish, with the record back where it was', async () => {
    record = RECORD('proven', { invitation: 'read', reason: 'firewall refused' })
    const w = await flow()
    expect(w.get('[data-testid="private-access-failed"]').text()).toContain('Closing the public door did not finish: firewall refused')
    w.unmount()
  })

  it('an invitation already read and not taken can be asked for again', async () => {
    record = RECORD('invited', { invitation: 'read' })
    const w = await flow()
    expect(w.find('[data-testid="private-access-show-invitation"]').exists()).toBe(false)
    await button(w, 'private-access-ask-again').trigger('click')
    await flushPromises()
    expect(posted('ask')).toHaveLength(1)
    w.unmount()
  })

  it('own tailnet: the sign-in link, the page keeps reading while it waits, then the new address', async () => {
    // trinity-enterprise#1456: the instance joins the person's own tailnet; the link waits 30 minutes.
    const own = (state, sw, extra = {}) => RECORD(state, { method: 'own_tailnet', switch: sw, ...extra })
    record = own('invited', { state: 'waiting', url: null }, { invitation: 'ready' })
    const w = await flow()
    expect(button(w, 'private-access-show-invitation').text()).toBe('Show my Tailscale sign-in link')
    await button(w, 'private-access-show-invitation').trigger('click')
    await flushPromises()
    expect(w.get('[data-testid="private-access-invitation"] a').text()).toBe('Open the Tailscale sign-in')
    expect(w.text()).toContain('It works for 30 minutes from now.')   // ent#1548: the clock starts when shown
    expect(w.find('[data-testid="private-access-tailnet-address"]').exists()).toBe(false)

    const before = reads()
    await vi.advanceTimersByTimeAsync(10 * 60 * 1000)       // past the pool's five minutes
    expect(reads()).toBeGreaterThan(before + 60)

    record = own('invited', { state: 'joined', url: 'https://trinity-ss-test.tail0d519f.ts.net' }, { invitation: 'read' })
    await vi.advanceTimersByTimeAsync(5000)
    await flushPromises()
    const link = w.get('[data-testid="private-access-tailnet-address"]')
    expect(link.attributes('href')).toBe('https://trinity-ss-test.tail0d519f.ts.net')
    expect(link.attributes('rel')).toBe('noopener noreferrer')
    const settled = reads()
    await vi.advanceTimersByTimeAsync(30000)
    expect(reads()).toBe(settled)                            // joined: nothing left to follow
    w.unmount()
  })

  it('asking again ends the earlier link: the person is told, and it is never shown again', async () => {
    // Abilityai/trinity-gateway#52 (9f64ab8): asking again queues a revoke of the earlier invite.
    record = RECORD('invited', { invitation: 'read' })
    const w = await flow()
    expect(w.text()).toContain('The earlier link then stops working.')
    w.unmount()

    record = RECORD('invited', { invitation: 'ready' })
    const store = usePrivateAccessStore()
    await store.load()
    const v = await flow()
    await button(v, 'private-access-show-invitation').trigger('click')
    await flushPromises()
    expect(v.get('[data-testid="private-access-invitation"] a').attributes('href')).toBe(INVITE)
    await store.ask()                                        // asked again (the card and Settings share the store)
    await flushPromises()
    record = RECORD('invited', { invitation: 'ready' })      // the pool shared a new invite
    await store.load()
    await flushPromises()
    expect(v.find('[data-testid="private-access-invitation"]').exists()).toBe(false)
    expect(button(v, 'private-access-show-invitation').exists()).toBe(true)
    v.unmount()
  })
  it('an invitation that is not a web address is never put in a link', async () => {
    record = RECORD('invited', { invitation: 'ready' })
    const store = usePrivateAccessStore()
    await store.load()
    const v = await flow()
    store.invitation = 'data:text/plain,hello'
    await flushPromises()
    expect(v.find('[data-testid="private-access-invitation"]').exists()).toBe(false)
    expect(v.find('a[href^="data:"]').exists()).toBe(false)
    v.unmount()
  })
})

// trinity-enterprise#1505, ruled by trinity-pm (blocking): a person is never left stuck.
describe('never stuck on the way (own tailnet)', () => {
  const SAID = 'Serve is not enabled on your tailnet.\nTo enable, visit:\n\n         https://login.tailscale.com/f/serve?node=nAbC123'
  const own = (state, sw, extra = {}) => RECORD(state, { method: 'own_tailnet', switch: sw, ...extra })
  const flow = async () => {
    const w = mount(PrivateAccessFlow, { attachTo: document.body })
    await flushPromises()
    return w
  }

  it('a tailnet without HTTPS certificates: what Tailscale said, the one setting, and a new link', async () => {
    record = own('invited', { state: 'join_failed', reason: 'this tailnet does not allow HTTPS certificates', said: SAID,
      fix: 'https_certificates', at: '2026-11-28T10:05:00Z' })
    const w = await flow()
    const step = w.get('[data-testid="private-access-step-invitation"]')
    expect(step.attributes('data-status')).toBe('current')
    expect(step.text()).toContain('turn on HTTPS Certificates')
    expect(w.get('[data-testid="private-access-tailscale-said"] pre').text()).toContain('Serve is not enabled on your tailnet.')
    expect(w.get('[data-testid="private-access-tailscale-said"] pre').text()).toContain('https://login.tailscale.com/f/serve?node=nAbC123')
    expect(step.text()).not.toContain('preparing')
    await button(w, 'private-access-ask-again').trigger('click')
    await flushPromises()
    expect(posted('ask')).toHaveLength(1)
    w.unmount()
  })

  it('a failure from before the latest ask is not read as this one', async () => {
    record = own('asked', { state: 'join_failed', reason: 'x', said: SAID, fix: 'https_certificates', at: '2026-11-28T09:00:00Z' })
    const w = await flow()
    expect(w.get('[data-testid="private-access-step-invitation"]').text()).toContain('preparing')
    expect(w.find('[data-testid="private-access-tailscale-said"]').exists()).toBe(false)
    w.unmount()
  })

  it('a sign-in link that stopped waiting offers a new one, never "preparing" for good', async () => {
    record = own('invited', null)
    const w = await flow()
    const step = w.get('[data-testid="private-access-step-invitation"]')
    expect(step.text()).not.toContain('preparing')
    expect(button(w, 'private-access-ask-again').exists()).toBe(true)
    w.unmount()
  })

  it.each([
    ['asked', { state: 'waiting', url: null, expires_at: '2999-01-01T00:00:00Z' }],
    ['invited', { state: 'join_failed', reason: 'the login link was not used in time', at: '2026-11-28T10:05:00Z' }],
    ['proven', { state: 'joined', url: 'https://trinity-ss-test.tail0d519f.ts.net' }],
  ])('going back to the public address works from %s', async (state, sw) => {
    record = own(state, sw)
    const w = await flow()
    await button(w, 'private-access-stay-public-button').trigger('click')
    await flushPromises()
    expect(posted('stay-public')).toHaveLength(1)
    expect(usePrivateAccessStore().record.state).toBe('not_asked')
    w.unmount()
  })

  it('no way back once the door is closed (that is reopen), and none on the share method', async () => {
    record = own('closed', { state: 'joined', url: 'https://trinity-ss-test.tail0d519f.ts.net' })
    const w = await flow()
    expect(w.find('[data-testid="private-access-stay-public"]').exists()).toBe(false)
    w.unmount()
    record = RECORD('invited', { invitation: 'read' })
    await usePrivateAccessStore().load()
    const v = await flow()
    expect(v.find('[data-testid="private-access-stay-public"]').exists()).toBe(false)
    v.unmount()
  })

  it('Settings keeps a join under way on screen when it is no longer offered, so the way back stays', async () => {
    record = { ...own('invited', { state: 'join_failed', reason: 'x', at: '2026-11-28T10:05:00Z' }), available: false }
    await useAssistantStore().loadStatus()
    const panel = mount(PrivateAccessPanel, { attachTo: document.body, global: { stubs: { RouterLink } } })
    await flushPromises()
    expect(button(panel, 'private-access-stay-public-button').exists()).toBe(true)
    panel.unmount()
  })
})

describe('closed: the mark and reopen in Settings', () => {
  const opts = { attachTo: document.body, global: { stubs: { RouterLink } } }
  const selfServe = async () => {
    const store = useAssistantStore()
    await store.loadStatus()
  }

  it('the mark shows only while the record says closed', async () => {
    record = RECORD('closed')
    await selfServe()
    const w = mount(PrivateAccessMark, opts)
    await flushPromises()
    expect(w.get('[data-testid="private-access-nav-mark"]').text()).toBe('Private: Tailscale only')
    record = RECORD('reopening')
    await usePrivateAccessStore().load()
    await flushPromises()
    expect(w.find('[data-testid="private-access-nav-mark"]').exists()).toBe(false)
    w.unmount()
  })

  it('the mark is quiet: the neutral badge, never the rose locked family, in the nav and in the flow', async () => {
    record = RECORD('closed')
    await selfServe()
    const mark = mount(PrivateAccessMark, opts)
    const panel = mount(PrivateAccessPanel, opts)
    await flushPromises()
    for (const badge of [mark.get('[data-testid="private-access-nav-mark"] span'), panel.get('[data-testid="private-access-mark"]')]) {
      expect(badge.classes()).toContain('bg-gray-100')
      expect(badge.classes().some((c) => c.includes('state-locked') || c.includes('rose'))).toBe(false)
    }
    mark.unmount()
    panel.unmount()
  })

  it('at phone width the nav mark is the dot alone; its words stay for a screen reader and come back from sm up', async () => {
    // Validation 5cr5xyypDQEyFdlu6-x9uA: at 390px the full label ran under the right-hand cluster.
    record = RECORD('closed')
    await selfServe()
    const w = mount(PrivateAccessMark, opts)
    await flushPromises()
    const link = w.get('[data-testid="private-access-nav-mark"]')
    const words = link.get('[data-testid="private-access-nav-mark-words"]')
    expect(words.text()).toBe('Private: Tailscale only')
    expect(words.classes()).toEqual(expect.arrayContaining(['sr-only', 'sm:not-sr-only']))
    expect(link.attributes('aria-label')).toBe('Private: Tailscale only. Reopen it in Settings.')
    expect(link.attributes('title')).toContain('only over Tailscale')
    w.unmount()
  })

  it('an instance that is not self-serve shows nothing new and asks nothing', async () => {
    leads = false
    record = RECORD('closed')
    await selfServe()
    const mark = mount(PrivateAccessMark, opts)
    const panel = mount(PrivateAccessPanel, opts)
    await flushPromises()
    expect(mark.html()).not.toContain('Private')
    expect(panel.find('[data-testid="private-access-panel"]').exists()).toBe(false)
    expect(reads()).toBe(0)
    mark.unmount()
    panel.unmount()
  })

  it('Settings reopens a closed instance; the assistant card does not offer it', async () => {
    record = RECORD('closed')
    await selfServe()
    const panel = mount(PrivateAccessPanel, opts)
    await flushPromises()
    await button(panel, 'private-access-reopen').trigger('click')
    await flushPromises()
    expect(posted('reopen')).toHaveLength(1)
    panel.unmount()
    record = RECORD('closed')
    await usePrivateAccessStore().load()
    const card = mount(PrivateAccessFlow, { props: { declinable: true }, attachTo: document.body })
    await flushPromises()
    expect(card.find('[data-testid="private-access-reopen"]').exists()).toBe(false)
    card.unmount()
  })

  it('a door closed while the switch is off can still be reopened', async () => {
    record = { ...RECORD('closed'), available: false }
    await selfServe()
    const panel = mount(PrivateAccessPanel, opts)
    await flushPromises()
    expect(button(panel, 'private-access-reopen').exists()).toBe(true)
    panel.unmount()
  })

  it('Settings offers it when it is available and public', async () => {
    await selfServe()
    const panel = mount(PrivateAccessPanel, opts)
    await flushPromises()
    expect(panel.get('[data-testid="private-access-panel"]').text()).toContain('Make it private')
    // ent#1505: a choice for connecting your own agent, never "Recommended"
    expect(panel.text()).toContain('so your own agent can reach it')
    expect(panel.text()).not.toContain('Recommended')
    expect(panel.find('[data-testid="private-access-decline"]').exists()).toBe(false)
    panel.unmount()
  })
})

// Validation FBfb8ZVj765B-jt4nfa1Hw (blocking): the usual path is that the person reads the sign-in link,
// uses it, and then serving fails. The panel must then drop the dead link and offer a new one.
describe('after a failed join the old link is gone and a new one can be asked for (own tailnet)', () => {
  const SAID = 'Serve is not enabled on your tailnet.\nTo enable, visit:\n\n         https://login.tailscale.com/f/serve?node=nAbC123'
  const own = (state, sw, extra = {}) => RECORD(state, { method: 'own_tailnet', switch: sw, ...extra })
  const flow = async () => {
    const w = mount(PrivateAccessFlow, { attachTo: document.body })
    await flushPromises()
    return w
  }
  const readTheLinkThenTheHostFails = async (sw) => {
    record = own('invited', { state: 'waiting', expires_at: '2999-01-01T00:00:00Z' }, { invitation: 'ready' })
    const w = await flow()
    await button(w, 'private-access-show-invitation').trigger('click')
    await flushPromises()
    expect(w.find('[data-testid="private-access-invitation"]').exists()).toBe(true)   // the link, read
    record = own('invited', { at: '2026-11-28T10:05:00Z', ...sw })
    await usePrivateAccessStore().load()
    await flushPromises()
    return w
  }

  it('the link was read, then Tailscale would not serve: no dead link, the Ask button, the setting', async () => {
    const w = await readTheLinkThenTheHostFails({ state: 'join_failed', reason: 'this tailnet does not allow HTTPS certificates',
      said: SAID, fix: 'https_certificates' })
    const step = w.get('[data-testid="private-access-step-invitation"]')
    expect(step.text()).toContain('turn on HTTPS Certificates')
    expect(w.find('[data-testid="private-access-tailscale-said"]').exists()).toBe(true)
    expect(w.find('[data-testid="private-access-invitation"]').exists()).toBe(false)
    expect(step.text()).not.toContain('It works for 30 minutes')
    expect(usePrivateAccessStore().invitation).toBe('')
    await button(w, 'private-access-ask-again').trigger('click')
    await flushPromises()
    expect(posted('ask')).toHaveLength(1)
    w.unmount()
  })

  it('the link was read, then serving failed for another reason: the Ask button, never the old link', async () => {
    const w = await readTheLinkThenTheHostFails({ state: 'join_failed', reason: 'tailscale could not serve this instance on the tailnet',
      said: 'serve: listener failed' })
    expect(w.find('[data-testid="private-access-invitation"]').exists()).toBe(false)
    expect(button(w, 'private-access-ask-again').exists()).toBe(true)
    w.unmount()
  })

  it('signed in but not served: it never says the sign-in did not finish', async () => {
    record = own('invited', { state: 'join_failed', reason: 'tailscale could not serve this instance on the tailnet', at: '2026-11-28T10:05:00Z' })
    const w = await flow()
    const text = w.get('[data-testid="private-access-step-invitation"]').text()
    expect(text).not.toContain('The sign-in did not finish')
    expect(text).toContain('You signed in, but Tailscale could not serve this instance on your tailnet.')
    expect(text).toContain('ask for a new sign-in link')
    w.unmount()
  })

  it('a link not used in time says so, once', async () => {
    record = own('invited', { state: 'join_failed', reason: 'the login link was not used in time', at: '2026-11-28T10:05:00Z' })
    const w = await flow()
    const text = w.get('[data-testid="private-access-step-invitation"]').text()
    expect(text).toContain('The sign-in link was not used in time. You can ask for a new sign-in link.')
    expect(text).not.toContain('did not finish')
    w.unmount()
  })

  // trinity-enterprise#1510: the login ended before the person signed in. Tailscale's words come with it, and
  // that must not read as "You signed in" (the `said` of a serve failure).
  it('a login tailscale stopped waiting on says so, with what it said, and never that the person signed in', async () => {
    record = own('invited', { state: 'join_failed', reason: 'tailscale stopped waiting for the sign-in',
      said: 'backend error: the IPN bus closed', at: '2026-11-28T10:05:00Z' })
    const w = await flow()
    const text = w.get('[data-testid="private-access-step-invitation"]').text()
    expect(text).toContain('The sign-in did not finish: Tailscale on this instance stopped waiting for it. You can ask for a new sign-in link.')
    expect(text).not.toContain('You signed in')
    expect(text).not.toContain('not used in time')
    expect(w.get('[data-testid="private-access-tailscale-said"]').text()).toContain('backend error: the IPN bus closed')
    w.unmount()
  })

  // trinity-enterprise#1510: signed in at the window's end, and tailscale never ran on the new profile in the
  // grace. Serving never ran, so the `said` it carries (the login command's text) must not read as a serve failure.
  it('a sign-in that went through but never started says so, and never that serving failed', async () => {
    record = own('invited', { state: 'join_failed', reason: 'the sign-in went through but tailscale did not start on the new tailnet in time',
      said: 'To authenticate, visit:\n\n\thttps://login.tailscale.com/a/abc123', at: '2026-11-28T10:05:00Z' })
    const w = await flow()
    const text = w.get('[data-testid="private-access-step-invitation"]').text()
    expect(text).toContain('You signed in, but Tailscale on this instance did not start on your tailnet in time. You can ask for a new sign-in link.')
    expect(text).not.toContain('could not serve')
    expect(text).not.toContain('did not finish')
    w.unmount()
  })

  it('a host that went back to its starting tailnet while the link waited says so', async () => {
    record = own('invited', { state: 'join_failed', reason: 'the host went back to its starting tailnet while the link waited',
      said: '', at: '2026-11-28T10:05:00Z' })
    const w = await flow()
    const text = w.get('[data-testid="private-access-step-invitation"]').text()
    expect(text).toContain('The sign-in did not finish: this instance went back to its own network while the link waited. You can ask for a new sign-in link.')
    expect(text).not.toContain('You signed in')
    w.unmount()
  })

  // trinity-enterprise#1510 (walk of 2026-12-06): the person signed in with an account on the network the instance
  // already starts on. Tailscale said "Success.", so it is neither "went back" nor a serve failure.
  it('a sign-in to the network the instance was already on says so, and asks for their own account', async () => {
    record = own('invited', { state: 'join_failed',
      reason: 'you signed in to the network this instance was already on; sign in with your own Tailscale account',
      said: 'To authenticate, visit:\n\n\thttps://login.tailscale.com/a/abc123\n\nSuccess.', tags_lost: 'tag:pool',
      at: '2026-11-28T10:05:00Z' })
    const w = await flow()
    const text = w.get('[data-testid="private-access-step-invitation"]').text()
    expect(text).toContain('You signed in to the network this instance was already on. Sign in with your own Tailscale account: ask for a new sign-in link.')
    expect(text).not.toContain('went back')
    expect(text).not.toContain('could not serve')
    expect(button(w, 'private-access-ask-again').exists()).toBe(true)
    w.unmount()
  })

  // trinity-enterprise#1510 (walk of 2026-12-06): the link was opened and the host still waits on it. A page that
  // does not hold the link (a reload, the other surface) used to offer "Show my Tailscale sign-in link" again.
  it('a waiting link already opened reads as a sign-in in progress, never as a link to show', async () => {
    record = own('invited', { state: 'waiting', expires_at: '2999-01-01T00:00:00Z', at: '2026-11-28T10:05:00Z' }, { invitation: 'read' })
    const w = await flow()
    const step = w.get('[data-testid="private-access-step-invitation"]')
    expect(step.text()).toContain('Signing in: finish it on the Tailscale page you opened. This updates by itself once you have signed in.')
    expect(w.find('[data-testid="private-access-show-invitation"]').exists()).toBe(false)
    expect(w.find('[data-testid="private-access-ask-again"]').exists()).toBe(false)
    expect(w.find('[data-testid="private-access-signin-in-progress"]').exists()).toBe(true)
    expect(step.text()).not.toContain('Show my Tailscale sign-in link')
    // The way out stays: the public address.
    expect(w.find('[data-testid="private-access-stay-public-button"]').exists()).toBe(true)
    w.unmount()
  })

  it('a page that still holds the opened link keeps it to open again', async () => {
    record = own('invited', { state: 'waiting', expires_at: '2999-01-01T00:00:00Z' }, { invitation: 'ready' })
    const w = await flow()
    await button(w, 'private-access-show-invitation').trigger('click')
    await flushPromises()
    record = { ...record, invitation: 'read' }
    await usePrivateAccessStore().load()
    await flushPromises()
    expect(w.find('[data-testid="private-access-invitation"]').exists()).toBe(true)
    expect(w.find('[data-testid="private-access-show-invitation"]').exists()).toBe(false)
    w.unmount()
  })

  it('a host-side error is not called a sign-in', async () => {
    record = own('invited', { state: 'error', reason: 'could not switch back to the starting tailnet', at: '2026-11-28T10:05:00Z' })
    const w = await flow()
    const text = w.get('[data-testid="private-access-step-invitation"]').text()
    expect(text).not.toContain('sign-in did not finish')
    expect(text).toContain('Connecting did not work: could not switch back to the starting tailnet.')
    expect(button(w, 'private-access-ask-again').exists()).toBe(true)
    w.unmount()
  })
})

// trinity-enterprise#1548 (first walk as a brand-new Tailscale user, 2026-12-07): what the person needs is said
// before any link is issued, from the gateway's one source (`prepare`); the missing setting is a button; a host that
// waits for HTTPS certificates on the person's network asks for no new sign-in; the link's clock starts when shown.
describe('what a person needs, in order, and the steps a new Tailscale user meets (ent#1548)', () => {
  const PREPARE = [
    { key: 'account', title: 'A Tailscale account of your own', how: 'It is free. Sign up with a personal login.', link: 'https://login.tailscale.com/start', link_label: 'Create a Tailscale account' },
    { key: 'device', title: 'Tailscale on this computer, signed in with that same login', how: 'Install it and sign in.', link: 'https://tailscale.com/download', link_label: 'Get Tailscale' },
    { key: 'https', title: 'HTTPS certificates switched on for that network', how: 'Open DNS, Enable HTTPS.', link: 'https://console.tailscale.com/admin/dns', link_label: 'Open DNS in the admin console' },
  ]
  const FIX = 'https://login.tailscale.com/f/serve?node=nAbC123'
  const own = (state, sw, extra = {}) => RECORD(state, { method: 'own_tailnet', switch: sw, prepare: PREPARE, ...extra })
  const flow = async () => {
    const w = mount(PrivateAccessFlow, { attachTo: document.body })
    await flushPromises()
    return w
  }

  it('before anything is asked, the card lists each step with how and a direct link, then when the clock starts', async () => {
    record = own('not_asked', null)
    const w = await flow()
    const list = w.get('[data-testid="private-access-prepare"]')
    for (const p of PREPARE) {
      const item = list.get(`[data-testid="private-access-prepare-${p.key}"]`)
      expect(item.text()).toContain(p.title)
      expect(item.text()).toContain(p.how)
      const a = item.get('a')
      expect(a.attributes('href')).toBe(p.link)
      expect(a.text()).toBe(p.link_label)
      expect(a.attributes('target')).toBe('_blank')
    }
    expect(w.get('[data-testid="private-access-prepare-then"]').text()).toContain('30 minutes from when it is shown')
    expect(button(w, 'private-access-ask').exists()).toBe(true)
    expect(calls.filter((c) => c.method === 'post')).toHaveLength(0)
    w.unmount()
  })

  it('a record without steps (an older gateway) shows no list, and a step linking anywhere but https is left out', async () => {
    record = own('not_asked', null, { prepare: [{ ...PREPARE[0], link: 'javascript:alert(1)' }] })
    const w = await flow()
    expect(w.find('[data-testid="private-access-prepare"]').exists()).toBe(false)
    w.unmount()
  })

  it('a link waiting to be shown says its 30 minutes start when it is shown', async () => {
    record = own('invited', { state: 'waiting', expires_at: '2999-01-01T00:00:00Z' }, { invitation: 'ready' })
    const w = await flow()
    expect(w.get('[data-testid="private-access-link-clock"]').text()).toBe('The link works for 30 minutes from when it is shown.')
    await button(w, 'private-access-show-invitation').trigger('click')
    await flushPromises()
    expect(w.get('[data-testid="private-access-invitation"]').text()).toContain('30 minutes from now')
    w.unmount()
  })

  it('signed in with HTTPS certificates off: a button to the setting, no new sign-in asked for, and the page keeps reading', async () => {
    const open = vi.spyOn(window, 'open').mockImplementation(() => null)
    record = own('invited', { state: 'needs_https', fix: 'https_certificates', fix_url: FIX, expires_at: '2999-01-01T00:00:00Z',
      at: '2026-11-28T10:05:00Z' })
    const w = await flow()
    const step = w.get('[data-testid="private-access-step-invitation"]')
    expect(step.text()).toContain('You do not sign in again')
    expect(button(w, 'private-access-ask-again').exists()).toBe(false)
    expect(button(w, 'private-access-show-invitation').exists()).toBe(false)
    const fix = button(w, 'private-access-fix')
    expect(fix.element.tagName).toBe('BUTTON')
    expect(fix.text()).toBe('Switch on HTTPS certificates')
    await fix.trigger('click')
    expect(open).toHaveBeenCalledWith(FIX, '_blank', 'noopener,noreferrer')
    const before = reads()
    await vi.advanceTimersByTimeAsync(10_000)
    expect(reads()).toBeGreaterThan(before)
    open.mockRestore()
    w.unmount()
  })

  it('the wait for HTTPS ran out: the setting is still a button, beside a new link to ask for', async () => {
    const open = vi.spyOn(window, 'open').mockImplementation(() => null)
    record = own('invited', { state: 'join_failed', reason: 'this tailnet does not allow HTTPS certificates', fix: 'https_certificates',
      fix_url: FIX, said: `Serve is not enabled on your tailnet.\nTo enable, visit:\n\n  ${FIX}`, at: '2026-11-28T10:05:00Z' })
    const w = await flow()
    await button(w, 'private-access-fix').trigger('click')
    expect(open).toHaveBeenCalledWith(FIX, '_blank', 'noopener,noreferrer')
    expect(button(w, 'private-access-ask-again').exists()).toBe(true)
    open.mockRestore()
    w.unmount()
  })

  it('no link from Tailscale: the button opens the DNS page from the steps', async () => {
    const open = vi.spyOn(window, 'open').mockImplementation(() => null)
    record = own('invited', { state: 'needs_https', fix: 'https_certificates', fix_url: null, expires_at: '2999-01-01T00:00:00Z' })
    const w = await flow()
    await button(w, 'private-access-fix').trigger('click')
    expect(open).toHaveBeenCalledWith('https://console.tailscale.com/admin/dns', '_blank', 'noopener,noreferrer')
    open.mockRestore()
    w.unmount()
  })
})
