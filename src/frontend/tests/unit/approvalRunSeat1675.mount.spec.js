// @vitest-environment jsdom
/**
 * abilityai/trinity-enterprise#1675 — the person seated as primary or approver
 * is told, before answering, that their yes runs the proposed action once as
 * their own turn, with the access the agent has when they chat with it; the
 * owner's card says the run is recorded as theirs. A decider whose yes will not
 * run it (no plain action, or the owner turned seat reach off) is told what to
 * do instead. The platform decides it per viewer (`approval_run.reach`,
 * `gate.runs_as_reach`); one rule says it on Operations, `/m` and the Workspace.
 * MOUNTED (#2918).
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { mount, flushPromises, RouterLinkStub } from '@vue/test-utils'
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
import { useClientPortalStore } from '@/stores/clientPortal'
import { useAuthStore } from '@/stores/auth'
import { http } from '@/utils/boundedHttp'
import PortalAsks from '@/components/portal/PortalAsks.vue'
import MobileAdmin from '@/views/MobileAdmin.vue'
import GatedSkillRequest from '@/components/operator/GatedSkillRequest.vue'

const SEAT = { code: 'approver', reach: 'seat', option: 'Send the invite', source: 'Sam (Workspace chat)', reply: true }
const ITEM = {
  id: 'uuid-1', request_id: 'invite-1', agent_name: 'scout', type: 'approval', priority: 'high',
  status: 'pending', title: 'Invite a teammate?', question: 'They asked in their chat.',
  options: ['Send the invite', 'Decline'], created_at: '2026-12-16T10:00:00Z', context: {},
  proposal: { action: 'Invite new-person@example.com to the shared drive' }, approval_run: SEAT,
}
const withRun = (run) => ({ ...ITEM, approval_run: run })

describe('approvalRunNotice — a seated decider', () => {
  it('says their yes runs it once as their own turn, with commands, and who reads the reply', () => {
    expect(approvalRunNotice(ITEM)).toBe(
      'Choosing “Send the invite” runs the proposed action once, in a new turn recorded as yours, ' +
      'with the access the agent has when you chat with it, commands included; a note you add goes ' +
      'with it. The agent\'s reply is posted to Sam (Workspace chat). Any other answer, or an ' +
      'instruction typed instead of choosing, does not run it with that access.')
  })

  it('says nothing is posted back when the request came from where no reply goes', () => {
    expect(approvalRunNotice(withRun({ ...SEAT, source: 'a reminder', reply: false })))
      .toContain('It came from a reminder; nothing is posted back there.')
  })

  it('tells them to message the agent when no answer runs it', () => {
    expect(approvalRunNotice(withRun({ code: 'limited', reason: 'not_an_approval', reach: 'seat' }))).toBe(
      'Your answer goes back to the agent, which cannot run shell commands for this. ' +
      'To have it done, message the agent yourself.')
  })

  it('tells them to ask the owner when the owner turned seat reach off', () => {
    expect(approvalRunNotice(withRun({ code: 'limited', reason: 'answerer_without_access', reach: 'none' }))).toBe(
      'Your answer goes back to the agent, which cannot run shell commands for this. ' +
      'To have the action run, ask the agent\'s owner.')
  })

  it('only the named option runs it', () => {
    expect(approvalRunLifts(ITEM, 'Send the invite')).toBe(true)
    expect(approvalRunLifts(ITEM, 'Decline')).toBe(false)
  })
})

describe('approvalRunNotice — the owner or an admin', () => {
  const OWNER = { ...SEAT, reach: 'owner' }

  it('says the run is recorded as theirs, with owner-level access', () => {
    expect(approvalRunNotice(withRun(OWNER))).toBe(
      'Choosing “Send the invite” runs the proposed action once, in a new turn recorded as yours, ' +
      'with owner-level access; a note you add goes with it. The agent\'s reply is posted to Sam ' +
      '(Workspace chat). Any other answer, or an instruction typed instead of choosing, does not run ' +
      'it with that access.')
  })

  it('keeps its limited line', () => {
    expect(approvalRunNotice(withRun({ code: 'limited', reason: 'no_proposal', reach: 'owner' })))
      .toBe('Your answer goes back to the agent without owner-level access: it cannot run shell ' +
        'commands for this. To have it done with that access, message the agent yourself.')
  })
})

describe('Workspace Inbox — PortalAsks (mounted)', () => {
  beforeEach(() => {
    localStorage.clear()
    sessionStorage.clear()
    setActivePinia(createPinia())
  })

  it('says it to the seated decider on the ask', () => {
    const store = useClientPortalStore()
    store.asks = [{
      id: 'p1', agent_name: 'scout', kind: 'approval', priority: 'high', title: 'Invite a teammate?',
      question: 'They asked in their chat.', options: ['Send the invite', 'Decline'],
      created_at: '2026-12-16T10:00:00Z', expires_at: null, status: 'pending', chat_id: null,
      sync: 'confirmed', aging: false, ended_at: null, ended_by: null,
      proposal: { action: 'Invite new-person@example.com' }, approval_run: SEAT,
    }]
    store.asksAvailable = true
    const w = mount(PortalAsks, { props: { agentName: 'scout' } })
    const notice = w.find('[data-testid="portal-ask-approval-run-p1"]')
    expect(notice.text()).toContain('in a new turn recorded as yours, with the access the agent has when you chat with it')
    expect(notice.text()).not.toContain('owner-level')
  })
})

describe('/m — MobileAdmin (mounted)', () => {
  let wrapper

  afterEach(() => { wrapper?.unmount(); wrapper = null })

  it('restates that the chosen option runs as their own turn', async () => {
    http.get.mockImplementation((url) => {
      if (url === '/api/operator-queue') return Promise.resolve({ data: { items: [ITEM], count: 1 } })
      if (url === '/api/notifications') return Promise.resolve({ data: { items: [], count: 0 } })
      return Promise.reject(new Error(`unexpected ${url}`))
    })
    const pinia = createPinia()
    setActivePinia(pinia)
    useAuthStore().isAuthenticated = true
    wrapper = mount(MobileAdmin, { global: { plugins: [pinia], stubs: { LoadFailed: true, InlineError: true } } })
    await flushPromises()
    const card = wrapper.find('[data-item-id="uuid-1"]')
    await card.findAll('[data-testid="queue-option"]')[0].trigger('click')
    expect(card.find('[data-testid="queue-consequence"]').text())
      .toBe('Sending Send the invite to scout — it runs the proposed action once, as your own turn.')
  })
})

describe('the gate card (mounted)', () => {
  const gateItem = (gateOver) => ({
    id: 'g1', agent_name: 'finance', request_id: 'gate-abc', type: 'approval', status: 'pending',
    options: ['Approve', 'Reject'], created_at: '2026-12-16T08:00:00Z', expires_at: null,
    proposal: { kind: 'gated_skill', input: '/pay-invoice 100 EUR' },
    gate: {
      skills: [{ name: 'pay-invoice', description: 'Pays one invoice.' }],
      requester: { kind: 'person', label: 'sam@example.com' }, state: 'pending',
      waiting_on: [], can_decide: true, request: null, ...gateOver,
    },
  })
  const hint = (over) => {
    setActivePinia(createPinia())
    return mount(GatedSkillRequest, { props: { item: gateItem(over) }, global: { stubs: { RouterLink: RouterLinkStub } } })
      .find('[data-testid="gate-card-hint"]').text()
  }

  it('tells a seated decider the run is their own turn, with commands', () => {
    expect(hint({ runs_as_approver: true, runs_as_reach: 'seat' })).toBe(
      'Approve runs it once, exactly as written, as your own turn: with the access the agent has ' +
      'when you chat with it, commands included. Its reply goes back to sam@example.com. Reject runs nothing.')
  })

  it('tells the owner the run is recorded as theirs', () => {
    expect(hint({ runs_as_approver: true, runs_as_reach: 'owner' })).toBe(
      'Approve runs it once, exactly as written, in a turn recorded as yours with owner-level access, ' +
      'and its reply goes back to sam@example.com. Reject runs nothing.')
  })

  it('keeps the plain hint for everyone else', () => {
    expect(hint({ runs_as_approver: false })).toBe('Approve runs it once, exactly as written. Reject runs nothing.')
  })
})
