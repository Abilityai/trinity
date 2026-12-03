// @vitest-environment jsdom
/**
 * trinity-enterprise#1437 — the owner or an admin is told, on the card and
 * BEFORE answering, what their answer will do: run the proposed action once with
 * owner-level access (and which option does), not run it, or nothing now. The
 * platform decides it per viewer (`approval_run`); one rule
 * (utils/operatorQueue.js::approvalRunNotice) says it on Operations, `/m` and
 * the Workspace Inbox — MOUNTED (#2918). A spoken yes never answers such an ask.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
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

import { approvalRunNotice, approvalRunLifts } from '@/utils/operatorQueue'
import { optionForAnswer, voiceMayAnswer } from '@/components/portal/portalDirectCall'
import { useOperatorQueueStore } from '@/stores/operatorQueue'
import { useClientPortalStore } from '@/stores/clientPortal'
import { useAuthStore } from '@/stores/auth'
import { http } from '@/utils/boundedHttp'
import QueueCard from '@/components/operator/QueueCard.vue'
import PortalAsks from '@/components/portal/PortalAsks.vue'
import MobileAdmin from '@/views/MobileAdmin.vue'

const RUN = { code: 'approver', option: 'Send the invite', source: 'Sam (Workspace chat)', reply: true }
const ITEM = {
  id: 'uuid-1', request_id: 'invite-1', agent_name: 'scout', type: 'approval', priority: 'high',
  status: 'pending', title: 'Invite a teammate?', question: 'They asked in their chat.',
  options: ['Send the invite', 'Decline'], created_at: '2026-11-30T10:00:00Z', context: {},
  proposal: { action: 'Invite new-person@example.com to the shared drive' }, approval_run: RUN,
}

describe('approvalRunNotice — the one rule', () => {
  it('names the option that runs it, with owner-level access, and who reads the reply', () => {
    const text = approvalRunNotice(ITEM)
    expect(text).toContain('“Send the invite”')
    expect(text).toContain('owner-level access')
    expect(text).toContain('posted to Sam (Workspace chat)')
    expect(text).toContain('a note you add goes with it')
    expect(text).toContain('an instruction typed instead of choosing, does not run it')
  })

  it('says nothing is posted back when the request came from where no reply goes', () => {
    const text = approvalRunNotice({ ...ITEM, approval_run: { ...RUN, source: 'a Slack conversation', reply: false } })
    expect(text).toContain('It came from a Slack conversation; nothing is posted back there.')
  })

  it('says when no answer runs it with that access, and when nothing wakes the agent', () => {
    expect(approvalRunNotice({ ...ITEM, approval_run: { code: 'limited', reason: 'no_proposal' } }))
      .toContain('without owner-level access')
    expect(approvalRunNotice({ ...ITEM, approval_run: { code: 'no_wake' } }))
      .toContain('not woken by answers')
  })

  it('says nothing without a verdict, for an ended ask, or for a code it does not know', () => {
    expect(approvalRunNotice({ ...ITEM, approval_run: null })).toBeNull()
    expect(approvalRunNotice({ ...ITEM, status: 'responded' })).toBeNull()
    expect(approvalRunNotice({ ...ITEM, approval_run: { code: 'later' } })).toBeNull()
  })

  it('only the named option runs it', () => {
    expect(approvalRunLifts(ITEM, 'Send the invite')).toBe(true)
    expect(approvalRunLifts(ITEM, 'Decline')).toBe(false)
    expect(approvalRunLifts({ ...ITEM, approval_run: { code: 'limited' } }, 'Send the invite')).toBe(false)
  })
})

describe('a spoken yes never answers an ask that runs with owner-level access', () => {
  const ask = { ...ITEM, kind: 'approval', options: ['Approve', 'Decline'] }

  it('is not offered on the call and maps to no option', () => {
    expect(voiceMayAnswer(ask)).toBe(false)
    expect(optionForAnswer(ask, 'yes')).toBeNull()
  })

  it('still answers any other approval', () => {
    const plain = { ...ask, approval_run: null }
    expect(voiceMayAnswer(plain)).toBe(true)
    expect(optionForAnswer(plain, 'yes')).toBe('Approve')
  })
})

describe('Operations — QueueCard (mounted)', () => {
  function mountCard(item) {
    const pinia = createPinia()
    setActivePinia(pinia)
    useOperatorQueueStore().items = [item]
    return mount(QueueCard, { props: { item }, global: { plugins: [pinia], stubs: { AgentAvatar: true } } })
  }

  it('says it on the open card, and the proposal does not scroll out of view', async () => {
    const w = mountCard(ITEM)
    await w.find('[data-testid="queue-card"]').trigger('click')
    expect(w.find('[data-testid="queue-approval-run"]').text()).toContain('“Send the invite”')
    expect(w.find('[data-testid="queue-proposal-rows"]').classes()).not.toContain('max-h-48')
    // A key wraps instead of clipping, so all of it is read.
    const key = w.find('[data-testid="queue-proposal-rows"] dt')
    expect(key.classes()).toContain('break-all')
    expect(key.classes()).not.toContain('truncate')
  })

  it('keeps the proposal in its scroll box and says nothing when there is no verdict', async () => {
    const w = mountCard({ ...ITEM, id: 'uuid-2', approval_run: null })
    await w.find('[data-testid="queue-card"]').trigger('click')
    expect(w.find('[data-testid="queue-approval-run"]').exists()).toBe(false)
    expect(w.find('[data-testid="queue-proposal-rows"]').classes()).toContain('max-h-48')
    // Every other card is drawn as it was: a long key is cut, not wrapped.
    expect(w.find('[data-testid="queue-proposal-rows"] dt').classes()).toContain('truncate')
  })
})

describe('Workspace Inbox — PortalAsks (mounted)', () => {
  beforeEach(() => {
    localStorage.clear()
    sessionStorage.clear()
    setActivePinia(createPinia())
  })

  function mountAsks(ask) {
    const store = useClientPortalStore()
    store.asks = [{ ...ask }]
    store.asksAvailable = true
    return mount(PortalAsks, { props: { agentName: 'scout' } })
  }

  const ask = {
    id: 'p1', agent_name: 'scout', kind: 'approval', priority: 'high', title: 'Invite a teammate?',
    question: 'They asked in their chat.', options: ['Send the invite', 'Decline'],
    created_at: '2026-11-30T10:00:00Z', expires_at: null, status: 'pending', chat_id: null,
    sync: 'confirmed', aging: false, ended_at: null, ended_by: null,
    proposal: { action: 'Invite new-person@example.com' }, approval_run: RUN,
  }

  it('says it on the ask', () => {
    const w = mountAsks(ask)
    const notice = w.find('[data-testid="portal-ask-approval-run-p1"]')
    expect(notice.exists()).toBe(true)
    expect(notice.text()).toContain('owner-level access')
  })

  it('says nothing to a viewer the platform sent no verdict for', () => {
    const w = mountAsks({ ...ask, approval_run: null })
    expect(w.find('[data-testid="portal-ask-approval-run-p1"]').exists()).toBe(false)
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

  it('says it on the card, and choosing the option restates what it runs', async () => {
    const w = await mountView([ITEM])
    const card = w.find('[data-item-id="uuid-1"]')
    expect(card.find('[data-testid="queue-approval-run"]').text()).toContain('owner-level access')
    await card.findAll('[data-testid="queue-option"]')[0].trigger('click')
    expect(card.find('[data-testid="queue-consequence"]').text())
      .toContain('runs the proposed action once, with owner-level access')
    await card.findAll('[data-testid="queue-option"]')[1].trigger('click')
    expect(card.find('[data-testid="queue-consequence"]').text()).toContain('reads this as your decision')
  })
})
