// @vitest-environment jsdom
/**
 * trinity-enterprise#1749 — the Workspace Inbox card for the two requests a
 * workflow run raises (`proposal.kind` = `workflow_approval` / `workflow_stop`).
 *
 * The platform writes the decision in words (title, question); the proposal
 * carries the ids for machines. On the card: no raw field rows in what the
 * person reads (they sit behind a closed "Details" disclosure), the answer
 * buttons read as words with a capital (the value sent stays the raw option),
 * and "Open the run" shows only to a person who can open the run page (a
 * platform account above the Workspace-only rung, on an install entitled to
 * workflows). Other request kinds keep their card unchanged.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'

const auth = { isAuthenticated: true, authHeader: {}, logout: vi.fn(), user: { role: 'operator' } }
vi.mock('@/stores/auth', () => ({ useAuthStore: () => auth }))
vi.mock('axios', () => {
  const mk = () => ({
    get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn(),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    defaults: { headers: { common: {} } },
  })
  return {
    default: Object.assign(
      { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn(), create: mk },
      { interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
        defaults: { headers: { common: {} } } },
    ),
  }
})

import { useClientPortalStore } from '@/stores/clientPortal'
import { useEnterpriseStore } from '@/stores/enterprise'
import PortalAsks from '@/components/portal/PortalAsks.vue'

const RUN_PATH = '/enterprise/workflows/release-note/runs/7'
const approvalProposal = {
  kind: 'workflow_approval', workflow_id: 'wf_1', run_id: 'wfr_85dfe09979344af4a262',
  station: 'gate', round: 1, releases: ['ship'], run_no: 7, workflow_slug: 'release-note',
  run_path: RUN_PATH,
}
const ask = (id, over = {}) => ({
  id, agent_name: 'scout', kind: 'approval', priority: 'medium',
  title: 'Approve “Check the note” in Release note?',
  question: 'Run 7, started by Dana, waits for your approval.',
  options: ['approve', 'reject'], decided_by_options: true,
  proposal: approvalProposal,
  created_at: '2026-12-17T10:00:00Z', expires_at: null, status: 'pending',
  chat_id: null, sync: 'confirmed', aging: false, ended_at: null, ended_by: null, ...over,
})

const tid = (w, id) => w.find(`[data-testid="${id}"]`)
let store
let wrapper
let router

beforeEach(() => {
  setActivePinia(createPinia())
  vi.clearAllMocks()
  auth.user = { role: 'operator' }
  store = useClientPortalStore()
  useEnterpriseStore()._setFeaturesForTest(['workflow_runs'])
  router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:p(.*)*', component: { template: '<div/>' } }] })
})
afterEach(() => { wrapper?.unmount(); wrapper = null })

async function mountAsks(asks) {
  store.asks = asks
  store.asksAvailable = true
  wrapper = mount(PortalAsks, { props: { agentName: 'scout' }, global: { plugins: [router] }, attachTo: document.body })
  await flushPromises()
  return wrapper
}

/** What a person reads: the card minus a CLOSED <details> body (a summary stays). */
function visibleText(w, id) {
  const card = tid(w, `portal-ask-${id}`).element.cloneNode(true)
  card.querySelectorAll('details:not([open])').forEach((d) => {
    [...d.childNodes].forEach((n) => { if (n.nodeName !== 'SUMMARY') n.remove() })
  })
  return card.textContent
}

describe('Workspace Inbox — workflow request card (ent#1749)', () => {
  for (const kind of ['workflow_approval', 'workflow_stop']) {
    it(`${kind}: no raw field rows in what the person reads; the rows sit behind a closed Details`, async () => {
      const w = await mountAsks([ask('a1', { proposal: { ...approvalProposal, kind } })])
      const text = visibleText(w, 'a1')
      for (const key of ['workflow_id', 'run_id', 'station', 'releases', 'run_no', 'workflow_slug', 'wfr_85dfe']) {
        expect(text).not.toContain(key)
      }
      expect(text).not.toContain('Proposed action')
      const details = tid(w, 'portal-ask-details-a1')
      expect(details.exists()).toBe(true)
      expect(details.element.tagName).toBe('DETAILS')
      expect(details.element.open).toBe(false)
      expect(details.find('summary').text()).toBe('Details')
      // the ids are still there for whoever opens it
      expect(details.find('[data-testid="queue-proposal"]').text()).toContain('wfr_85dfe09979344af4a262')
    })
  }

  it('the answer buttons read as words with a capital; the value sent stays the raw option', async () => {
    const answer = vi.spyOn(store, 'answerAsk').mockResolvedValue({})
    const w = await mountAsks([ask('a2')])
    const chips = w.findAll('[data-testid="portal-ask-option-a2"]')
    expect(chips.map((c) => c.text())).toEqual(['Approve', 'Reject'])
    await chips[0].trigger('click')
    await flushPromises()
    expect(answer).toHaveBeenCalledWith('a2', expect.objectContaining({ response: 'approve' }))
  })

  it('a stop request: Retry / Cancel', async () => {
    const w = await mountAsks([ask('a3', { options: ['retry', 'cancel'], proposal: { ...approvalProposal, kind: 'workflow_stop' } })])
    expect(w.findAll('[data-testid="portal-ask-option-a3"]').map((c) => c.text())).toEqual(['Retry', 'Cancel'])
  })

  it('"Open the run" links the run page for a person who can open it', async () => {
    const w = await mountAsks([ask('a4')])
    const link = tid(w, 'portal-ask-run-a4')
    expect(link.exists()).toBe(true)
    expect(link.text()).toBe('Open the run')
    expect(link.attributes('href')).toBe(RUN_PATH)
  })

  it('no link for a Workspace-only person', async () => {
    auth.user = { role: 'user' }
    const w = await mountAsks([ask('a5')])
    expect(tid(w, 'portal-ask-run-a5').exists()).toBe(false)
  })

  it('no link when the install is not entitled to workflows', async () => {
    useEnterpriseStore()._setFeaturesForTest([])
    const w = await mountAsks([ask('a6')])
    expect(tid(w, 'portal-ask-run-a6').exists()).toBe(false)
  })

  it('no link for a reader with no platform account (a client)', async () => {
    auth.user = null
    const w = await mountAsks([ask('a7')])
    expect(tid(w, 'portal-ask-run-a7').exists()).toBe(false)
  })

  it('a path that is not a run page is never linked', async () => {
    const w = await mountAsks([ask('a8', { proposal: { ...approvalProposal, run_path: 'https://evil.example/x', workflow_slug: null } })])
    expect(tid(w, 'portal-ask-run-a8').exists()).toBe(false)
  })

  it('other request kinds keep their card: rows shown open, options as written', async () => {
    const w = await mountAsks([ask('a9', { options: ['approve', 'reject'], decided_by_options: false, proposal: { action: 'deploy', target: 'staging' } })])
    expect(tid(w, 'portal-ask-details-a9').exists()).toBe(false)
    expect(visibleText(w, 'a9')).toContain('Proposed action')
    expect(w.findAll('[data-testid="portal-ask-option-a9"]').map((c) => c.text())).toEqual(['approve', 'reject'])
    expect(tid(w, 'portal-ask-run-a9').exists()).toBe(false)
  })
})
