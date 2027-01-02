// @vitest-environment jsdom
/**
 * ent#1756: the press through the real assistant store — each change goes
 * through /tools/confirm in order, the answer line is sent, and the page's
 * turn carries `workflow_cards` only where the instance has workflows.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'

const posts = []
let turns = []
vi.mock('axios', () => ({ default: { get: vi.fn(async (url) => ({ data: url === '/api/settings/feature-flags' ? { enterprise_features: ['workflow_runs'] } : [] })), post: vi.fn(async () => ({ data: {} })) } }))
vi.mock('@/api', () => {
  const post = vi.fn(async (url, body) => {
    posts.push([url, body])
    if (url.endsWith('/turn')) { turns.push(body); return { data: { status: 'final', conversation_id: 'c1', text: 'Saved.', cards: [] } } }
    if (url.endsWith('/tools/confirm')) return { data: { ok: true, content: '{}' } }
    if (url.endsWith('/workflows/check')) return { data: { ok: true, refusals: [], agents: [], message: 'Ready to save.' } }
    return { data: {} }
  })
  const get = vi.fn(async (url) => (url.endsWith('/form')
    ? { data: { workflow: { id: 'w2', slug: 'b', name: 'B as saved' }, version: { id: 'v1', version_no: 1 }, definition: { stations: [] } } }
    : { data: [] }))
  return { default: { get, post, put: get, delete: get } }
})
vi.mock('vue-router', () => ({ useRoute: () => ({ path: '/', params: {}, query: {} }), useRouter: () => ({ push: async () => {} }) }))

import { useAssistantStore } from '@/stores/assistant'
import { useEnterpriseStore } from '@/stores/enterprise'
import { useAuthStore } from '@/stores/auth'

const card = { action: 'workflows', changes: [{ kind: 'create', definition: { name: 'A', stations: [{ key: 'a', name: 'A step', after: [], agent: 'x', playbook: 'p' }] } }, { kind: 'pause', workflow: 'w2', name: 'B' }] }

describe('the workflows press through the store (ent#1756)', () => {
  beforeEach(() => { setActivePinia(createPinia()); posts.length = 0; turns = [] })

  it('checks, then saves in order, then sends the one answer line', async () => {
    const s = useAssistantStore()
    s.messages = [{ id: 'm1', role: 'assistant', content: 'Here.', cards: [{ id: 'c1', state: 'open', label: 'Workflows: A, B', card }] }]
    await s.answerCard('m1', 'c1', true, { path: '/' })
    const tools = posts.filter(([u]) => u.endsWith('/tools/confirm')).map(([, b]) => b.tool)
    expect(tools).toEqual(['declare_workflow', 'pause_workflow'])
    expect(posts.filter(([u]) => u === '/api/enterprise/workflows/check')).toHaveLength(1)
    expect(s.messages[0].cards[0].state).toBe('done')
    expect(s.messages[0].cards[0].record).toEqual({ 0: 'saved', 1: 'saved' })
    const told = turns.at(-1)?.message || ''
    expect(told).toContain('Done: Workflows: Saved: A (starts by hand). Switched off: B as saved.')
  })

  it('the turn says workflow_cards only when the instance has workflows', async () => {
    const s = useAssistantStore()
    useEnterpriseStore()._setFeaturesForTest([])
    await s.send('hello', { path: '/' })
    expect(turns.at(-1).context.workflow_cards).toBeUndefined()
    useEnterpriseStore()._setFeaturesForTest(['workflow_runs'])
    await s.send('again', { path: '/' })
    expect(turns.at(-1).context.workflow_cards).toBe(true)
  })

  it('a turn leaves while the entitlements read is still pending, and starts that read beside it', async () => {
    const axios = (await import('axios')).default
    let answer
    axios.get.mockImplementationOnce(() => new Promise((resolve) => { answer = resolve }))
    useAuthStore().isAuthenticated = true
    const s = useAssistantStore()
    expect(useEnterpriseStore().featureFlagsLoaded).toBe(false)
    await s.send('hello', { path: '/' })
    // the message went at once, without workflow_cards: the read has not answered
    expect(turns).toHaveLength(1)
    expect(turns[0].message).toContain('hello')
    expect(turns[0].context.workflow_cards).toBeUndefined()
    // the read was started beside the turn
    expect(axios.get).toHaveBeenCalledWith('/api/settings/feature-flags', expect.anything())
    answer({ data: { enterprise_features: ['workflow_runs'] } })
    await vi.waitFor(() => expect(useEnterpriseStore().featureFlagsLoaded).toBe(true))
  })

  it('a failed entitlements read never holds or loses the message', async () => {
    const axios = (await import('axios')).default
    axios.get.mockImplementationOnce(async () => { throw new Error('flags down') })
    useAuthStore().isAuthenticated = true
    const s = useAssistantStore()
    await s.send('hello', { path: '/' })
    expect(turns).toHaveLength(1)
    expect(turns[0].message).toContain('hello')
    expect(turns[0].context.workflow_cards).toBeUndefined()
  })

  it('once the entitlements are known, the next turn says workflow_cards: true', async () => {
    useAuthStore().isAuthenticated = true
    const s = useAssistantStore()
    await s.send('hello', { path: '/' })
    await vi.waitFor(() => expect(useEnterpriseStore().featureFlagsLoaded).toBe(true))
    await s.send('again', { path: '/' })
    expect(turns.at(-1).context.workflow_cards).toBe(true)
  })

  it('the heading takes the name read from the instance (Must 4)', () => {
    const s = useAssistantStore()
    s.messages = [{ id: 'm1', role: 'assistant', content: 'Here.', cards: [{ id: 'c1', state: 'open', label: 'Workflows: A, switch off a workflow', card }] }]
    s.nameWorkflowsCard('m1', 'c1', ['', 'B as saved'])
    expect(s.messages[0].cards[0].label).toBe('Workflows: A, switch off B as saved')
  })
})
