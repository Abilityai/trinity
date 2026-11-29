// @vitest-environment jsdom
/**
 * ent#1424 — changes the owner's own agent proposed, waiting for the person's click.
 * Mounted with the real component and the real store over a mocked api.
 *
 * Pinned: the list names the agent's key and shows the full arguments; Confirm
 * posts to the proposal's own confirm route with NO body (the stored arguments
 * run, nothing the page holds); Decline posts decline; an expired proposal says
 * so; nothing waiting shows nothing; the header says what the agent used of the
 * one allowance.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const calls = []
let pending
let confirmAnswer

vi.mock('@/api', () => {
  const client = {
    get: vi.fn(async (url) => {
      calls.push({ method: 'get', url })
      if (url === '/api/enterprise/assistant/proposals') return { data: { proposals: pending, cap: 10 } }
      return { data: {} }
    }),
    post: vi.fn(async (url, body) => {
      calls.push({ method: 'post', url, body })
      if (url.endsWith('/confirm')) {
        if (confirmAnswer instanceof Error) throw confirmAnswer
        return { data: confirmAnswer }
      }
      return { data: { declined: true } }
    }),
  }
  return { default: client }
})

const PROPOSAL = {
  id: 'p_ABCDEFGHIJKLMNOPQR', kind: 'tool', tool: 'delete_agent', args: { name: 'scout' },
  key_name: 'laptop agent', conversation_id: 'c1', created_at: 1, expires_at: 2,
}

async function mountIt() {
  const { default: AssistantProposals } = await import('../../src/components/assistant/AssistantProposals.vue')
  const w = mount(AssistantProposals)
  await flushPromises()
  return w
}

describe('ent#1424 AssistantProposals', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    calls.length = 0
    pending = [{ ...PROPOSAL }]
    confirmAnswer = { ok: true, content: 'deleted' }
  })

  it('names the agent key and shows the full arguments', async () => {
    const w = await mountIt()
    expect(w.text()).toContain('Waiting for you · 1 from your agent')
    expect(w.text()).toContain('your agent started with key laptop agent')
    expect(w.get('[data-testid="assistant-proposal-args"]').text()).toContain('"name": "scout"')
  })

  it('Confirm runs the stored proposal by id and sends no arguments', async () => {
    const w = await mountIt()
    await w.get(`[data-testid="assistant-proposal-confirm-${PROPOSAL.id}"]`).trigger('click')
    await flushPromises()
    const post = calls.find((c) => c.method === 'post')
    expect(post.url).toBe(`/api/enterprise/assistant/proposals/${PROPOSAL.id}/confirm`)
    expect(post.body).toBeUndefined()
    expect(w.find(`[data-testid="assistant-proposal-${PROPOSAL.id}"]`).exists()).toBe(false)
    expect(w.get('[data-testid="assistant-proposal-note"]').text()).toBe('Done.')
  })

  it('Decline posts decline', async () => {
    const w = await mountIt()
    await w.get(`[data-testid="assistant-proposal-decline-${PROPOSAL.id}"]`).trigger('click')
    await flushPromises()
    expect(calls.find((c) => c.method === 'post').url).toBe(`/api/enterprise/assistant/proposals/${PROPOSAL.id}/decline`)
  })

  it('an expired proposal says so and leaves the list', async () => {
    confirmAnswer = Object.assign(new Error('gone'), {
      response: { status: 404, data: { detail: { code: 'no_such_proposal', message: 'That proposal has expired or was already answered.' } } },
    })
    const w = await mountIt()
    await w.get(`[data-testid="assistant-proposal-confirm-${PROPOSAL.id}"]`).trigger('click')
    await flushPromises()
    expect(w.get('[data-testid="assistant-proposal-note"]').text()).toContain('expired')
    expect(w.find(`[data-testid="assistant-proposal-${PROPOSAL.id}"]`).exists()).toBe(false)
  })

  it('nothing waiting shows nothing', async () => {
    pending = []
    const w = await mountIt()
    expect(w.find('[data-testid="assistant-proposals"]').exists()).toBe(false)
  })

  it("the header says what the agent used of the one allowance", async () => {
    const { useAssistantStore } = await import('../../src/stores/assistant')
    const store = useAssistantStore()
    const allowance = { plan: 'free', period_hours: 24, messages_left: 20, messages_limit: 25, reached: null, resets_at: null }
    store.status = { available: true, contacted: true, reachable: true, plan: 'free', allowance }
    expect(store.planLine).not.toContain('your agent')
    store.status = { ...store.status, allowance: { ...allowance, agent_messages_used: 3 } }
    expect(store.planLine).toContain('your agent used 3')
  })
})
