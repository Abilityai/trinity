// @vitest-environment jsdom
/**
 * trinity-enterprise#1872 — the three event gaps closed after checkpoint C.
 *
 * 1. A build from the assistant panel is `agent_created` with source
 *    `assistant` and the number it created, read where the panel reads the
 *    finished build back (its answer, or the read after a reload) — once.
 * 2. `subscription_page_opened` says which screen it was opened from (the
 *    route name only).
 * 3. `help_opened` says which tab the help panel opened on.
 *
 * Real assistant store and a mounted HelpChatWidget; the instance is faked at
 * the HTTP seams and `track` is the spy.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'

const track = vi.hoisted(() => vi.fn())
vi.mock('@/utils/productAnalytics', () => ({ track }))
vi.mock('../../src/utils/productAnalytics', () => ({ track }))

const DESIGN_ID = 'd-agency'
const state = vi.hoisted(() => ({ buildFails: false, built: [] }))

vi.mock('axios', () => {
  const get = vi.fn(async () => ({ data: [] }))
  const ax = { get, post: vi.fn(async () => ({ data: {} })), put: vi.fn(async () => ({ data: {} })), delete: vi.fn(async () => ({ data: {} })),
    defaults: { headers: { common: {} } }, interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } } }
  return { default: { ...ax, create: vi.fn(() => ax) } }
})

vi.mock('@/api', () => {
  const respond = (url) => {
    if (url === `/api/enterprise/assistant/designs/${DESIGN_ID}/build`) {
      if (state.buildFails) throw Object.assign(new Error('refused'), { response: { status: 409, data: { detail: 'Already built.' } } })
      return { agents: [
        { name: 'acme-front-door', created: true, files: 9, schedule: null, problem: '' },
        { name: 'acme-ledger', created: true, files: 4, schedule: null, problem: '' },
        { name: 'acme-broken', created: false, files: 0, schedule: null, problem: 'no room' },
      ] }
    }
    if (url === '/api/enterprise/assistant/subscription/terms') return { version: '1' }
    if (url === '/api/version') return { help: { docs_qa: false, bug_reporting: true } }
    if (url === '/api/agents') return state.built.map((name) => ({ name }))
    if (String(url).includes('/turn')) return { status: 'final', conversation_id: 'c1', text: 'ok', cards: [] }
    return {}
  }
  const call = () => vi.fn(async (url) => ({ status: 200, data: respond(url) }))
  return { default: { get: call(), post: call(), put: call(), delete: call() } }
})
vi.mock('vue-router', () => ({ useRoute: () => ({ name: 'Dashboard', path: '/', params: {}, query: {} }), useRouter: () => ({ push: async () => {} }) }))

import { useAssistantStore } from '@/stores/assistant'
import HelpChatWidget from '@/components/HelpChatWidget.vue'

const flush = () => new Promise((r) => setTimeout(r, 0))
const built = () => track.mock.calls.filter(([name]) => name === 'agent_created')

function buildCard(store, extra = {}) {
  store.messages = [{ id: 'm1', role: 'assistant', text: 'Here is the team.', cards: [
    { id: 'c1', state: 'open', label: 'Build "Agency"', ...extra,
      card: { action: 'build', design_id: DESIGN_ID, design: { title: 'Agency', agents: [{ name: 'acme-front-door' }, { name: 'acme-ledger' }] } } }] }]
}

beforeEach(() => {
  setActivePinia(createPinia())
  track.mockClear()
  state.buildFails = false
  state.built = []
})

describe('agent_created from the assistant build', () => {
  it('the Build answer is one agent_created: source assistant, the count created, no names', async () => {
    const store = useAssistantStore()
    buildCard(store)
    await store.answerCard('m1', 'c1', true, { name: 'Dashboard', path: '/' })
    await flush()
    expect(built()).toEqual([['agent_created', { source: 'assistant', created_count: 2 }]])
    expect(JSON.stringify(track.mock.calls)).not.toContain('acme')
  })

  it('nothing when the build was refused', async () => {
    state.buildFails = true
    const store = useAssistantStore()
    buildCard(store)
    await store.answerCard('m1', 'c1', true, { name: 'Dashboard', path: '/' })
    await flush()
    expect(built()).toEqual([])
  })

  it('a build read back after a reload counts what is on the instance, once', async () => {
    state.built = ['acme-front-door', 'acme-ledger']
    const store = useAssistantStore()
    buildCard(store, { state: 'making', since: Date.now() })
    await store.followBuild('m1', 'c1', { name: 'Dashboard', path: '/' })
    await flush()
    expect(built()).toEqual([['agent_created', { source: 'assistant', created_count: 2 }]])
  })

  it('a build the page already counted is not counted again by the read-back', async () => {
    state.built = ['acme-front-door', 'acme-ledger']
    const store = useAssistantStore()
    buildCard(store, { state: 'making', since: Date.now(), counted: true })
    await store.followBuild('m1', 'c1', { name: 'Dashboard', path: '/' })
    await flush()
    expect(built()).toEqual([])
  })
})

describe('subscription_page_opened from', () => {
  it('carries the route name the panel was opened from', async () => {
    const store = useAssistantStore()
    store.status = { subscribing: true, plan_offered: 'grow' }
    await store.openAccount('AgentDetail')
    expect(track).toHaveBeenCalledWith('subscription_page_opened', { from: 'AgentDetail' })
  })

  it('the upgrade card passes the screen it was answered on', async () => {
    const store = useAssistantStore()
    store.status = { subscribing: true, plan_offered: 'grow' }
    store.messages = [{ id: 'm1', role: 'assistant', text: '', cards: [{ id: 'c1', state: 'open', label: 'Upgrade', card: { action: 'upgrade' } }] }]
    await store.answerCard('m1', 'c1', true, { name: 'Settings', path: '/settings' })
    await flush()
    expect(track).toHaveBeenCalledWith('subscription_page_opened', { from: 'Settings' })
  })
})

describe('help_opened tab', () => {
  it('names the tab the panel opened on, and the one it reopens on', async () => {
    const w = mount(HelpChatWidget, { attachTo: document.body })
    await flush(); await nextTick()
    await w.get('button[aria-label="Open help chat"]').trigger('click')
    // Ask is switched off on this instance, so the panel opens on Bug.
    expect(track).toHaveBeenLastCalledWith('help_opened', { tab: 'bug' })
    const feature = w.findAll('[role="tab"]').find((t) => t.text() === 'Feature')
    await feature.trigger('click')
    await w.get('[role="dialog"]').trigger('keydown', { key: 'Escape' })
    await nextTick()
    await w.get('button[aria-label="Open help chat"]').trigger('click')
    expect(track).toHaveBeenLastCalledWith('help_opened', { tab: 'feature' })
    expect(track.mock.calls.filter(([n]) => n === 'help_opened')).toHaveLength(2)
    w.unmount()
  })
})
