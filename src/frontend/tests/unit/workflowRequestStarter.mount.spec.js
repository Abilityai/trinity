// @vitest-environment jsdom
/**
 * trinity-enterprise#1749 follow-up — the person who started a run cannot
 * approve a step that cannot be undone. They are told so in plain words where
 * they read the request, before they press anything, not only as a refusal
 * after:
 *
 * - the Workspace Inbox card: the platform works out, for each viewer, the
 *   answers that viewer may not give and the sentence they read
 *   (`not_approvable: { text, options }`). Nothing about it is written on the
 *   request every addressee reads, so for anyone else the card — Details
 *   included — holds no sentence, no raw field rows and no starter's address.
 * - the run page: the decision's `starter_text` is a visible line (before, the
 *   starter's reason sat only in a screen-reader span and a hover title, behind
 *   the "Waiting for …" line).
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { mount, flushPromises, RouterLinkStub } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { reactive } from 'vue'

const auth = { isAuthenticated: true, authHeader: {}, logout: vi.fn(), user: { role: 'operator' } }
vi.mock('@/stores/auth', () => ({ useAuthStore: () => auth }))
const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
vi.mock('axios', () => {
  const inst = {
    get: (...a) => http.get(...a),
    post: (...a) => http.post(...a),
    put: vi.fn(),
    delete: vi.fn(),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    defaults: { headers: { common: {} } },
  }
  return { default: { ...inst, create: () => inst } }
})
globalThis.ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} }
const route = reactive({ params: { slug: 'release-note', runNo: '7' } })
vi.mock('vue-router', async (orig) => ({ ...(await orig()), useRoute: () => route }))

import { useClientPortalStore } from '@/stores/clientPortal'
import PortalAsks from '@/components/portal/PortalAsks.vue'
import WorkflowRun from '@/views/enterprise/workflows/WorkflowRun.vue'
import { setReader } from '@/stores/workflows'

const NOTICE = 'You started this run, so you cannot approve it: “Send the note” cannot be undone. Someone else must approve it; you can still reject it.'
const proposal = {
  kind: 'workflow_approval', workflow_id: 'wf_1', run_id: 'wfr_85dfe09979344af4a262',
  station: 'gate', round: 1, releases: ['ship'], run_no: 7, workflow_slug: 'release-note',
  run_path: '/enterprise/workflows/release-note/runs/7',
}
const STARTER = { not_approvable: { text: NOTICE, options: ['approve'] } }
const ask = (id, over = {}) => ({
  id, agent_name: 'scout', kind: 'approval', priority: 'medium',
  title: 'Approve “Sign-off” in “Release note”?',
  question: 'Run 7 of “Release note”, started by Dana, is waiting for this approval.',
  options: ['approve', 'reject'], decided_by_options: true, proposal,
  created_at: '2026-12-17T10:00:00Z', expires_at: null, status: 'pending',
  chat_id: null, sync: 'confirmed', aging: false, ended_at: null, ended_by: null, ...over,
})
const tid = (w, id) => w.find(`[data-testid="${id}"]`)

let wrapper
beforeEach(() => {
  setActivePinia(createPinia())
  setReader(null)
  vi.clearAllMocks()
  auth.user = { role: 'operator' }
})
afterEach(() => { wrapper?.unmount(); wrapper = null })

async function mountAsks(asks, clientEmail) {
  const store = useClientPortalStore()
  store.asks = asks
  store.asksAvailable = true
  store.clientEmail = clientEmail
  wrapper = mount(PortalAsks, { props: { agentName: 'scout' }, attachTo: document.body, global: { stubs: { 'router-link': RouterLinkStub, RouterLink: RouterLinkStub } } })
  await flushPromises()
  return { w: wrapper, store }
}

describe('Workspace Inbox — the starter is told before pressing Approve (ent#1749)', () => {
  it('the starter reads why, and is offered Reject only', async () => {
    const { w } = await mountAsks([ask('s1', STARTER)], 'dana@example.com')
    const note = tid(w, 'portal-ask-starter-s1')
    expect(note.exists()).toBe(true)
    expect(note.text()).toBe(NOTICE)
    expect(w.findAll('[data-testid="portal-ask-option-s1"]').map((c) => c.text())).toEqual(['Reject'])
  })

  it('the starter can still reject from the card', async () => {
    const { w, store } = await mountAsks([ask('s2', STARTER)], 'dana@example.com')
    const answer = vi.spyOn(store, 'answerAsk').mockResolvedValue({})
    await w.findAll('[data-testid="portal-ask-option-s2"]')[0].trigger('click')
    await flushPromises()
    expect(answer).toHaveBeenCalledWith('s2', expect.objectContaining({ response: 'reject' }))
  })

  it('another approver reads no sentence, no raw rows and no address, Details open, and both answers', async () => {
    const { w } = await mountAsks([ask('s3')], 'bob@example.com')
    tid(w, 'portal-ask-details-s3').element.open = true
    await flushPromises()
    expect(tid(w, 'portal-ask-starter-s3').exists()).toBe(false)
    expect(w.text()).not.toContain('cannot approve it')
    expect(w.text()).not.toContain('not_approvable')
    expect(w.text()).not.toContain('dana@example.com')
    expect(w.findAll('[data-testid="portal-ask-option-s3"]').map((c) => c.text())).toEqual(['Approve', 'Reject'])
  })

  it('the card reads the platform\'s per-viewer field, never the viewer\'s address', async () => {
    const { w } = await mountAsks([ask('s4')], 'dana@example.com')
    expect(tid(w, 'portal-ask-starter-s4').exists()).toBe(false)
    expect(w.findAll('[data-testid="portal-ask-option-s4"]').map((c) => c.text())).toEqual(['Approve', 'Reject'])
  })

  it('an ended request shows no notice', async () => {
    const { w } = await mountAsks([ask('s5', { ...STARTER, status: 'responded', ended_at: '2026-12-17T11:00:00Z' })], 'dana@example.com')
    expect(tid(w, 'portal-ask-starter-s5').exists()).toBe(false)
  })
})

const B = '/api/enterprise/workflows'
const RUN = {
  id: 'run-7', run_no: 7, label: 'Run 7', state: 'running', state_text: 'Waiting for approval', workflow: { slug: 'release-note', name: 'Release note' },
  steps: [{ station_key: 'gate', state: 'awaiting_approval' }],
  page_steps: [
    { key: 'gate', name: 'Sign-off', who: 'Release', kind: 'person', kind_label: 'Person', state: 'awaiting_approval', state_text: 'Waiting for a person' },
    { key: 'ship', name: 'Send the note', who: 'scout', kind: 'ai', kind_label: 'AI', state: 'pending', state_text: 'Not started' },
  ],
  header: {},
  waits_for: { kind: 'person', keys: ['gate'], people_email: ['bob@example.com'], text: 'Waiting for Release to approve or reject Sign-off.' },
  may: { approve: false, reject: true, retry: false, cancel: true },
  may_text: { approve: 'You started this run, so you may not approve the step that cannot be undone.', reject: 'You may reject Sign-off.' },
  stop_line: null,
  decision: {
    key: 'gate', title: 'Decide: Sign-off', text: 'Approving lets Send the note run; Send the note cannot be undone. Rejecting ends the run; it cannot be resumed.',
    may_decide: false, may_approve: false, may_reject: true,
    why_not_text: 'You started this run, so someone else must approve the step that cannot be undone.',
    waits_for_text: 'Waiting for release to decide: bob@example.com.',
    starter_text: NOTICE,
    next_steps: [{ key: 'ship', name: 'Send the note', irreversible: true }],
  },
}

describe('the run page — the starter is told in a line they see (ent#1749)', () => {
  beforeEach(() => {
    http.get.mockReset()
    http.get.mockImplementation(async (url) => {
      if (url === `${B}/by-slug/release-note/runs/7`) return { data: RUN }
      if (url === `${B}/by-slug/release-note`) return { data: { id: 'wf_1', slug: 'release-note', name: 'Release note', version_no: 1, steps: [] } }
      if (url.endsWith('/events')) return { data: { events: [], total: 0, latest: 1 } }
      return { data: {} }
    })
  })

  it('starter_text is visible, beside who it waits for', async () => {
    wrapper = mount(WorkflowRun, { global: { stubs: { NavBar: true, 'router-link': RouterLinkStub, RouterLink: RouterLinkStub } } })
    await flushPromises()
    const line = tid(wrapper, 'run-decision-starter')
    expect(line.exists()).toBe(true)
    expect(line.text()).toBe(NOTICE)
    expect(line.classes()).not.toContain('sr-only')
    expect(line.element.closest('.sr-only')).toBeNull()
    expect(tid(wrapper, 'run-decision-waits-for').text()).toContain('Waiting for release to decide')
    expect(tid(wrapper, 'run-approve').exists()).toBe(false)
  })

  it('no starter line when the decision has none', async () => {
    http.get.mockImplementation(async (url) => {
      if (url === `${B}/by-slug/release-note/runs/7`) return { data: { ...RUN, decision: { ...RUN.decision, starter_text: null } } }
      if (url.endsWith('/events')) return { data: { events: [], total: 0, latest: 1 } }
      return { data: {} }
    })
    wrapper = mount(WorkflowRun, { global: { stubs: { NavBar: true, 'router-link': RouterLinkStub, RouterLink: RouterLinkStub } } })
    await flushPromises()
    expect(tid(wrapper, 'run-decision-starter').exists()).toBe(false)
  })
})
