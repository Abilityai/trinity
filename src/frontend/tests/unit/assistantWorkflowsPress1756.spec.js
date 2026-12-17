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
vi.mock('axios', () => ({ default: { get: vi.fn(async () => ({ data: [] })), post: vi.fn(async () => ({ data: {} })) } }))
vi.mock('@/api', () => {
  const post = vi.fn(async (url, body) => {
    posts.push([url, body])
    if (url.endsWith('/turn')) { turns.push(body); return { data: { status: 'final', conversation_id: 'c1', text: 'Saved.', cards: [] } } }
    if (url.endsWith('/tools/confirm')) return { data: { ok: true, content: '{}' } }
    return { data: {} }
  })
  const get = vi.fn(async () => ({ data: [] }))
  return { default: { get, post, put: get, delete: get } }
})
vi.mock('vue-router', () => ({ useRoute: () => ({ path: '/', params: {}, query: {} }), useRouter: () => ({ push: async () => {} }) }))

import { useAssistantStore } from '@/stores/assistant'
import { useEnterpriseStore } from '@/stores/enterprise'

const card = { action: 'workflows', changes: [{ kind: 'create', definition: { name: 'A', stations: [{ key: 'a', name: 'A step', after: [], agent: 'x', playbook: 'p' }] } }, { kind: 'pause', workflow: 'w2', name: 'B' }] }

describe('the workflows press through the store (ent#1756)', () => {
  beforeEach(() => { setActivePinia(createPinia()); posts.length = 0; turns = [] })

  it('checks, then saves in order, then sends the one answer line', async () => {
    const s = useAssistantStore()
    s.messages = [{ id: 'm1', role: 'assistant', content: 'Here.', cards: [{ id: 'c1', state: 'open', label: 'Workflows: A, B', card }] }]
    await s.answerCard('m1', 'c1', true, { path: '/' })
    const tools = posts.filter(([u]) => u.endsWith('/tools/confirm')).map(([, b]) => b.tool)
    expect(tools).toEqual(['check_workflow', 'declare_workflow', 'pause_workflow'])
    expect(s.messages[0].cards[0].state).toBe('done')
    expect(s.messages[0].cards[0].record).toEqual({ 0: 'saved', 1: 'saved' })
    const told = turns.at(-1)?.message || ''
    expect(told).toContain('Done: Workflows: Saved: A (starts by hand). Switched off: B.')
  })

  it('the turn says workflow_cards only when the instance has workflows', async () => {
    const s = useAssistantStore()
    await s.send('hello', { path: '/' })
    expect(turns.at(-1).context.workflow_cards).toBeUndefined()
    useEnterpriseStore()._setFeaturesForTest(['workflow_runs'])
    await s.send('again', { path: '/' })
    expect(turns.at(-1).context.workflow_cards).toBe(true)
  })
})
