// @vitest-environment jsdom
/**
 * trinity-enterprise#1450 — the faces show on the board without a reload.
 *
 * A system template build creates its agents first and installs their avatars
 * afterwards (enterprise `assistant/builder.py`). The `agent_created` broadcasts
 * refetch the board while the avatars are still missing, and nothing broadcasts
 * the avatar, so the tiles kept their initials until the page was reloaded
 * (second real walk, 2026-12-01). The build's result is the one moment the page
 * knows the faces are in: answering the Build card re-reads the board's own
 * list (the network store, whose nodes the Grid draws), not only the agents store.
 *
 * Real assistant store + real network store; the instance is faked at the two
 * HTTP seams they use (`@/api` for the panel, `axios` for the board).
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'

const DESIGN_ID = 'd-agency'
const NEW = 'front-door'
let faces       // whether GET /api/agents reports the built agents' avatars yet
let buildFails  // the build route refuses

const fleet = () => [
  { name: 'corbin', status: 'running', avatar_url: '/api/agents/corbin/avatar?v=1' },
  { name: NEW, status: 'running', avatar_url: faces ? `/api/agents/${NEW}/avatar?v=2026-12-01T12:10:00Z` : null },
]

vi.mock('axios', () => {
  const get = vi.fn(async (url) => {
    if (url === '/api/agents') return { data: fleet() }
    if (url === '/api/agents/permissions-edges') return { data: { edges: [] } }
    return { data: {} }
  })
  const ax = { get, post: vi.fn(async () => ({ data: {} })), put: vi.fn(async () => ({ data: {} })), delete: vi.fn(async () => ({ data: {} })) }
  return { default: ax }
})

vi.mock('@/api', () => {
  const respond = (url) => {
    if (url === `/api/enterprise/assistant/designs/${DESIGN_ID}/build`) {
      if (buildFails) throw Object.assign(new Error('refused'), { response: { status: 409, data: { detail: 'Already built.' } } })
      faces = true   // the build installs the avatars before it answers
      return { agents: [{ name: NEW, created: true, files: 9, schedule: null, problem: '' }],
        team: { line: 'Set titles on 1, avatars on 1.' } }
    }
    if (url === '/api/enterprise/assistant/turn' || url === '/api/enterprise/assistant/turn/continue') {
      return { status: 'final', conversation_id: 'c1', text: 'It is built.', cards: [] }
    }
    if (url === '/api/agents') return fleet()
    return {}
  }
  const call = () => vi.fn(async (url) => ({ status: 200, data: respond(url) }))
  return { default: { get: call(), post: call(), put: call(), delete: call() } }
})
vi.mock('vue-router', () => ({ useRoute: () => ({ path: '/', params: {}, query: {} }), useRouter: () => ({ push: async () => {} }) }))

import { useAssistantStore } from '@/stores/assistant'
import { useNetworkStore } from '@/stores/network'

const flush = () => new Promise((r) => setTimeout(r, 0))

function buildCard(store) {
  store.messages = [{ id: 'm1', role: 'assistant', text: 'Here is the team.', cards: [
    { id: 'c1', state: 'open', label: 'Build "Agency"',
      card: { action: 'build', design_id: DESIGN_ID, design: { title: 'Agency', agents: [{ name: NEW }] } } }] }]
}

const tile = (network, name) => network.nodes.find((n) => n.id === name)

describe('a built team shows its faces on the board without a reload (ent#1450)', () => {
  let assistant
  let network
  beforeEach(async () => {
    setActivePinia(createPinia())
    faces = false
    buildFails = false
    network = useNetworkStore()
    assistant = useAssistantStore()
    // The board as the agent_created refetch left it: the agent is there, its face is not yet.
    await network.fetchAgents()
    expect(tile(network, NEW).data.avatarUrl).toBe(null)
    buildCard(assistant)
  })

  it('the Build answer re-reads the board, so the new tile carries its avatar', async () => {
    await assistant.answerCard('m1', 'c1', true, { path: '/' })
    await flush()
    expect(assistant.messages[0].cards[0].state).toBe('done')
    expect(tile(network, NEW).data.avatarUrl).toBe(`/api/agents/${NEW}/avatar?v=2026-12-01T12:10:00Z`)
  })

  it('a refused build still re-reads the board (it may have made some of it)', async () => {
    buildFails = true
    faces = true   // what it did make before it was refused
    await assistant.answerCard('m1', 'c1', true, { path: '/' })
    await flush()
    expect(assistant.messages[0].cards[0].state).toBe('refused')
    expect(tile(network, NEW).data.avatarUrl).toBe(`/api/agents/${NEW}/avatar?v=2026-12-01T12:10:00Z`)
  })

  it('a declined card leaves the board as it was', async () => {
    faces = true
    await assistant.answerCard('m1', 'c1', false, { path: '/' })
    await flush()
    expect(assistant.messages[0].cards[0].state).toBe('declined')
    expect(tile(network, NEW).data.avatarUrl).toBe(null)
  })
})
