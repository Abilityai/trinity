// @vitest-environment jsdom
/**
 * trinity-enterprise#1749 (validation must-fix) — a workflow run's starter may
 * not approve a step that cannot be undone. The platform works that out for
 * each viewer (`not_approvable: { text, options }` on the person's own row)
 * and writes nothing about it on the request every addressee reads. The
 * operator queue card, `/m` and (in notApprovableDetail1749) the queue item
 * detail show the sentence to that person and withhold Approve, like the
 * Workspace Inbox; anyone else reads the card unchanged, with no sentence and
 * no raw field rows. MOUNTED (#2918).
 */
import { describe, it, expect, afterEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

vi.mock('axios', () => {
  const inst = {
    get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn(),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    defaults: { headers: { common: {} } },
  }
  return { default: { ...inst, create: () => inst } }
})
vi.mock('@/api', () => ({ default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() } }))
vi.mock('vue-router', () => ({
  useRoute: () => ({ query: { tab: 'ops' } }),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  RouterLink: { template: '<a><slot /></a>' },
}))
vi.mock('@/utils/boundedHttp', () => ({
  http: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}))

import { notApprovable, answerableChips } from '@/utils/operatorQueue'
import { useOperatorQueueStore } from '@/stores/operatorQueue'
import { useAuthStore } from '@/stores/auth'
import { http } from '@/utils/boundedHttp'
import QueueCard from '@/components/operator/QueueCard.vue'
import MobileAdmin from '@/views/MobileAdmin.vue'

const NOTICE = 'You started this run, so you cannot approve it: “Send the note” cannot be undone. Someone else must approve it; you can still reject it.'
const PROPOSAL = {
  kind: 'workflow_approval', workflow_id: 'wf_1', run_id: 'wfr_85dfe09979344af4a262',
  station: 'gate', round: 1, releases: ['ship'], run_no: 7, workflow_slug: 'release-note',
  run_path: '/enterprise/workflows/release-note/runs/7',
}
const row = (id, over = {}) => ({
  id, request_id: `gate-workflow-approval-wfr_85dfe09979344af4a262-gate-1-${id}`, agent_name: 'scout',
  type: 'approval', priority: 'medium', status: 'pending', raised_by: 'gate',
  title: 'Approve “Sign-off” in “Release note”?',
  question: 'Run 7 of “Release note”, started by Dana, is waiting for this approval.',
  options: ['approve', 'reject'], decided_by_options: true, created_at: '2026-12-17T10:00:00Z',
  context: {}, proposal: PROPOSAL, approval_run: null, not_approvable: null, ...over,
})
const STARTER = { not_approvable: { text: NOTICE, options: ['approve'] } }

describe('notApprovable — the one rule', () => {
  it('reads the viewer\'s own withheld answers, pending rows only', () => {
    expect(notApprovable(row('a', STARTER))).toEqual({ text: NOTICE, options: ['approve'] })
    expect(answerableChips(row('a', STARTER))).toEqual(['reject'])
    expect(notApprovable(row('b'))).toBeNull()
    expect(answerableChips(row('b'))).toEqual(['approve', 'reject'])
    expect(notApprovable(row('c', { ...STARTER, status: 'responded' }))).toBeNull()
    expect(notApprovable(row('d', { not_approvable: { text: '', options: ['approve'] } }))).toBeNull()
    expect(notApprovable(row('e', { not_approvable: { text: NOTICE, options: [] } }))).toBeNull()
  })
})

describe('Operations — QueueCard (mounted)', () => {
  function mountCard(item) {
    const pinia = createPinia()
    setActivePinia(pinia)
    useOperatorQueueStore().items = [item]
    return mount(QueueCard, { props: { item }, global: { plugins: [pinia], stubs: { AgentAvatar: true } } })
  }
  const options = (w) => w.findAll('button').map((b) => b.text().trim().toLowerCase())
    .filter((t) => t === 'approve' || t === 'reject')

  it('the starter reads why and is offered Reject only', async () => {
    const w = mountCard(row('q1', STARTER))
    await w.find('[data-testid="queue-card"]').trigger('click')
    expect(w.find('[data-testid="queue-not-approvable"]').text()).toBe(NOTICE)
    expect(options(w)).toEqual(['reject'])
  })

  it('another approver reads no sentence, no raw rows, and both answers', async () => {
    const w = mountCard(row('q2'))
    await w.find('[data-testid="queue-card"]').trigger('click')
    expect(w.find('[data-testid="queue-not-approvable"]').exists()).toBe(false)
    expect(w.text()).not.toContain('cannot approve it')
    expect(w.text()).not.toContain('not_approvable')
    expect(options(w)).toEqual(['approve', 'reject'])
  })
})

describe('/m — MobileAdmin (mounted)', () => {
  let wrapper
  afterEach(() => { wrapper?.unmount(); wrapper = null })

  async function mountView(items) {
    http.get.mockImplementation((url) => {
      if (url === '/api/operator-queue') return Promise.resolve({ data: { items, count: items.length } })
      if (url === '/api/notifications') return Promise.resolve({ data: { items: [], count: 0 } })
      return Promise.reject(new Error(`unexpected ${url}`))
    })
    const pinia = createPinia()
    setActivePinia(pinia)
    useAuthStore().isAuthenticated = true
    wrapper = mount(MobileAdmin, { global: { plugins: [pinia], stubs: { LoadFailed: true, InlineError: true } } })
    await flushPromises()
    return wrapper
  }

  it('the starter reads why and is offered Reject only; another approver is unchanged', async () => {
    const w = await mountView([row('m1', STARTER), row('m2')])
    const mine = w.find('[data-item-id="m1"]')
    expect(mine.find('[data-testid="queue-not-approvable"]').text()).toBe(NOTICE)
    expect(mine.findAll('[data-testid="queue-option"]').map((b) => b.text().trim().toLowerCase())).toEqual(['reject'])
    const theirs = w.find('[data-item-id="m2"]')
    expect(theirs.find('[data-testid="queue-not-approvable"]').exists()).toBe(false)
    expect(theirs.text()).not.toContain('cannot approve it')
    expect(theirs.text()).not.toContain('not_approvable')
    expect(theirs.findAll('[data-testid="queue-option"]').map((b) => b.text().trim().toLowerCase())).toEqual(['approve', 'reject'])
  })
})
