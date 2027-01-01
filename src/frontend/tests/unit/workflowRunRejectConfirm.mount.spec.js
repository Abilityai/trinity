// @vitest-environment jsdom
/**
 * trinity-enterprise#1549 review (trinity#5252, smaller 6): Reject ends the
 * run for good, so one click does not do it. Reject asks first, in words on
 * screen (not only sr-only or a title), and only the confirm sends it.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises, RouterLinkStub } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { reactive } from 'vue'

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
vi.mock('axios', () => {
  const inst = {
    get: (...a) => http.get(...a), post: (...a) => http.post(...a),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    defaults: { headers: { common: {} } },
  }
  return { default: { ...inst, create: () => inst } }
})
globalThis.ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} }
const route = reactive({ params: { slug: 'notify', runNo: '3' } })
vi.mock('vue-router', async (orig) => ({ ...(await orig()), useRoute: () => route }))

import WorkflowRun from '../../src/views/enterprise/workflows/WorkflowRun.vue'
import { setReader } from '../../src/stores/workflows'

const stubs = { NavBar: true, 'router-link': RouterLinkStub, RouterLink: RouterLinkStub }
const RUN = {
  id: 'run-3', run_no: 3, title: 'Run 3', workflowName: 'Notify', state: 'running', state_text: 'Waiting for approval',
  steps: [{ key: 'approve', name: 'Approve', agent: 'ruby', kind: 'person', kind_label: 'Person', after: [] }],
  pageSteps: [{ key: 'approve', name: 'Approve', who: 'The primary of ruby', kind: 'person', kind_label: 'Person', state: 'awaiting_approval', state_text: 'Waiting for a person' }],
  states: { approve: 'waiting' }, header: {},
  waits_for: { kind: 'person', keys: ['approve'], people_email: [], text: 'Waiting.' },
  may: { approve: true, reject: true, retry: false, cancel: false },
  may_text: { approve: 'You may approve Approve.', reject: 'You may reject Approve; the run ends and cannot be resumed.' },
  stop_line: null,
  decision: { key: 'approve', title: 'Decide: Approve', text: 'Approving lets the run finish. Rejecting ends the run; it cannot be resumed.',
    may_decide: true, may_approve: true, may_reject: true, why_not_text: null, waits_for_text: null },
}
const rejects = () => http.post.mock.calls.filter((c) => String(c[0]).endsWith('/reject'))

beforeEach(() => {
  setActivePinia(createPinia())
  http.post.mockReset()
  http.post.mockResolvedValue({ data: {} })
  setReader({ run: async () => RUN, events: async () => ({ events: [], total: 0, latest: 8 }) })
})

async function view() {
  const w = mount(WorkflowRun, { global: { stubs } })
  await flushPromises()
  return w
}

describe('Reject asks first (trinity#5252 smaller 6)', () => {
  it('one click on Reject sends nothing and shows what rejecting does, on screen', async () => {
    const w = await view()
    await w.get('[data-testid="run-reject"]').trigger('click')
    await flushPromises()
    expect(rejects()).toHaveLength(0)
    const ask = w.get('[data-testid="run-reject-confirm"]')
    expect(ask.attributes('role')).toBe('alertdialog')
    expect(ask.text()).toContain('the run ends and cannot be resumed')
    expect(ask.element.closest('.sr-only')).toBeNull()
  })

  it('the confirm rejects; "Keep it waiting" sends nothing and closes the ask', async () => {
    const w = await view()
    await w.get('[data-testid="run-reject"]').trigger('click')
    await w.get('[data-testid="run-reject-keep"]').trigger('click')
    await flushPromises()
    expect(rejects()).toHaveLength(0)
    expect(w.find('[data-testid="run-reject-confirm"]').exists()).toBe(false)

    await w.get('[data-testid="run-reject"]').trigger('click')
    await w.get('[data-testid="run-reject-yes"]').trigger('click')
    await flushPromises()
    expect(rejects()).toHaveLength(1)
    expect(rejects()[0][0]).toBe('/api/enterprise/workflows/runs/run-3/steps/approve/reject')
  })
})
