// @vitest-environment jsdom
/**
 * trinity-enterprise#1421 — connect your own agent once the instance is private.
 *
 * One connect path: the `local-move` card of #1353 (`/trinity:connect`, the
 * plugins), mounted here through the real AssistantLocalMove, PrivateAccessFlow
 * and stores, with the instance's routes faked at the api seam.
 *
 * - Not self-serve: the card is exactly as before, and private access is never read.
 * - Public self-serve: the card recommends making the instance private first,
 *   and still carries the outside-access step for a person who declines.
 * - Closed: no outside-access step (access came on with the door), unless an
 *   admin turned it off by hand; the closed door offers the same card as
 *   "Connect your own agent", connect steps only.
 * - Reopen says agent access goes off first, and says so once it did.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const BASE = '/api/enterprise/assistant/private-access'
const calls = []
let leads        // status.leads_setup: a self-serve instance
let record       // what GET /private-access answers
let access       // what GET /api/settings/mcp-external-access answers for `enabled` (undefined → 500)
let reopenAnswer

const RECORD = (state, extra = {}) => ({ available: true, state, work: null, invitation: null, proof: null,
  agent_access: state === 'closed', reason: null, updated_at: '2026-11-28T10:00:00Z', ...extra })

vi.mock('@/api', () => {
  const respond = (method, url) => {
    calls.push({ method, url })
    if (url === '/api/settings/mcp-external-access') {
      if (access === undefined) throw Object.assign(new Error('down'), { response: { status: 500 } })
      return { enabled: access, source: 'settings', set_by: access ? 'private_access' : null }
    }
    if (url === BASE && method === 'get') return { ...record, in_use: [] }
    if (url === `${BASE}/reopen` && method === 'post') {
      record = reopenAnswer
      return reopenAnswer
    }
    return {}
  }
  const call = (method) => vi.fn(async (url) => ({ status: 200, data: respond(method, url) }))
  return { default: { get: call('get'), post: call('post'), put: call('put'), delete: call('delete') } }
})
vi.mock('vue-router', () => ({ useRoute: () => ({ path: '/', query: {} }), useRouter: () => ({ push: async () => {} }) }))

import AssistantLocalMove from '@/components/assistant/AssistantLocalMove.vue'
import PrivateAccessFlow from '@/components/privateAccess/PrivateAccessFlow.vue'
import { useAssistantStore } from '@/stores/assistant'

const keys = (w) => w.findAll('[data-testid^="local-move-"]').map((li) => li.attributes('data-testid').slice('local-move-'.length))
const privateReads = () => calls.filter((c) => c.method === 'get' && c.url === BASE).length

async function card() {
  useAssistantStore().status = leads ? { available: true, leads_setup: true } : { available: true }
  const w = mount(AssistantLocalMove)
  await flushPromises()
  return w
}

beforeEach(() => {
  setActivePinia(createPinia())
  calls.length = 0
  leads = true
  record = RECORD('not_asked')
  access = false
  reopenAnswer = { ...RECORD('reopening', { work: 'reopen' }), agent_access_turned_off: true }
})

describe('the local-move card, where the instance is not self-serve', () => {
  it('is exactly as before, and private access is never read', async () => {
    leads = false
    const w = await card()
    expect(keys(w)).toEqual(['access', 'plugins', 'connect', 'analyse', 'move'])
    expect(w.text()).not.toContain('private')
    expect(privateReads()).toBe(0)
  })
})

describe('the local-move card on a public self-serve instance', () => {
  it('recommends making the instance private first, and keeps the old way for a person who declines', async () => {
    const w = await card()
    expect(keys(w)).toEqual(['private', 'access', 'plugins', 'connect', 'analyse', 'move'])
    const first = w.get('[data-testid="local-move-private"]')
    expect(first.text()).toContain('Recommended')
    expect(first.find('a').attributes('href')).toBe('/settings?tab=general#private-access')
  })

  it('does not recommend it where the gateway does not offer it', async () => {
    record = { available: false, state: null }
    const w = await card()
    expect(keys(w)).toEqual(['access', 'plugins', 'connect', 'analyse', 'move'])
  })

  it('with outside access already on, says nothing about outside access', async () => {
    access = true
    const w = await card()
    expect(keys(w)).toEqual(['private', 'plugins', 'connect', 'analyse', 'move'])
  })
})

describe('the local-move card on a closed instance', () => {
  beforeEach(() => { record = RECORD('closed') })

  it('has no outside-access step: access came on when the door closed', async () => {
    access = true
    const w = await card()
    expect(keys(w)).toEqual(['plugins', 'connect', 'analyse', 'move'])
  })

  it('has none either when the switch cannot be read', async () => {
    access = undefined
    const w = await card()
    expect(keys(w)).toEqual(['plugins', 'connect', 'analyse', 'move'])
  })

  it('keeps the step, honestly, where an admin turned outside access off by hand', async () => {
    access = false
    const w = await card()
    expect(keys(w)[0]).toBe('access')
  })
})

describe('the closed door offers the same card', () => {
  it('as "Connect your own agent", with the connect steps of #1353 and no outside-access step', async () => {
    record = RECORD('closed')
    access = true
    useAssistantStore().status = { available: true, leads_setup: true }
    const w = mount(PrivateAccessFlow, { props: { reopenable: true } })
    await flushPromises()
    const own = w.get('[data-testid="private-access-own-agent"]')
    expect(own.text()).toContain('Connect your own agent')
    expect(keys(own)).toEqual(['plugins', 'connect'])
    expect(own.text()).toContain('/trinity:connect')
    expect(own.text()).toContain(window.location.origin)
  })

  it('is not offered before the door is closed', async () => {
    record = RECORD('proven')
    useAssistantStore().status = { available: true, leads_setup: true }
    const w = mount(PrivateAccessFlow, { props: { reopenable: true } })
    await flushPromises()
    expect(w.find('[data-testid="private-access-own-agent"]').exists()).toBe(false)
  })
})

describe('reopen', () => {
  it('says agent access goes off first, and says so once it did', async () => {
    record = RECORD('closed')
    access = true
    useAssistantStore().status = { available: true, leads_setup: true }
    const w = mount(PrivateAccessFlow, { props: { reopenable: true } })
    await flushPromises()
    expect(w.text()).toContain('Agent access over MCP turns off first')
    await w.get('[data-testid="private-access-reopen"]').trigger('click')
    await flushPromises()
    expect(w.get('[data-testid="private-access-agent-off"]').text()).toContain('Agent access over MCP is off')
  })

  it('does not claim it turned off where it was not this feature\'s to turn off', async () => {
    record = RECORD('closed')
    reopenAnswer = { ...reopenAnswer, agent_access_turned_off: false }
    useAssistantStore().status = { available: true, leads_setup: true }
    const w = mount(PrivateAccessFlow, { props: { reopenable: true } })
    await flushPromises()
    await w.get('[data-testid="private-access-reopen"]').trigger('click')
    await flushPromises()
    expect(w.find('[data-testid="private-access-agent-off"]').exists()).toBe(false)
  })
})
