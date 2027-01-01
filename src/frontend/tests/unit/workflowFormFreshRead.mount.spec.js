// @vitest-environment jsdom
/**
 * trinity-enterprise#1549 review (trinity#5252, must-fix 4): the change form
 * prefills only from a read made for THIS visit. The store's `form` slot
 * outlives the page, so a prefill taken from it before the visit's own read
 * lands shows the last workflow (or the version before a save) — and Save
 * then writes that stale definition over the workflow being edited.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises, RouterLinkStub } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { reactive } from 'vue'

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn() }))
vi.mock('axios', () => {
  const inst = {
    get: (...a) => http.get(...a), post: (...a) => http.post(...a), put: (...a) => http.put(...a),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } }, defaults: { headers: { common: {} } },
  }
  return { default: { ...inst, create: () => inst } }
})
const route = reactive({ params: {} })
vi.mock('vue-router', async (orig) => ({ ...(await orig()), useRoute: () => route, useRouter: () => ({ push: vi.fn() }) }))

import WorkflowForm from '../../src/views/enterprise/workflows/WorkflowForm.vue'
import { setReader } from '../../src/stores/workflows'

const stubs = { NavBar: true, 'router-link': RouterLinkStub, RouterLink: RouterLinkStub }
const B = '/api/enterprise/workflows'
const LIMITS = {
  defaults: { open_runs: 3, waiting_approvals: 2, starts: { count: 10, per: 'hour' } },
  ceilings: { open_runs: 50, waiting_approvals: 50, starts: { hour: 120, day: 1000 } },
}
const pb = (name) => ({ name, description: `Does ${name}.`, script: false, argument_hint: null, parameters: [], results: [], gated: false, selectable: true, message: null })
const CATALOG = {
  agents: [{ name: 'ruby', is_owner: true, running: true, agreement: 'yours', decider: null, agreement_message: 'Your agent.', playbooks: [pb('draft-note'), pb('send-note')] }],
  limits: LIMITS,
  examples: [],
}
const station = (key, playbook, instructions) => ({
  key, agent: 'ruby', playbook, after: [], when: null, inputs: {}, outputs: {}, check: null, ...(instructions ? { instructions } : {}),
})
const FORM = (id, slug, name, stations) => ({
  workflow: { id, slug, name },
  version: { id: `${id}_v`, version_no: 1 },
  definition: { slug, name, stop_owner: null, stations },
  limits: { open_runs: 4, waiting_approvals: 2, starts: { count: 10, per: 'hour' } },
  limit_numbers: LIMITS, editable: true, reason: null, message: null,
})
const ALPHA = FORM('wf_A', 'alpha', 'Alpha', [station('draft', 'draft-note')])
const BETA = FORM('wf_B', 'beta', 'Beta', [station('send', 'send-note')])

let check
beforeEach(() => {
  setActivePinia(createPinia())
  http.put.mockReset()
  http.put.mockResolvedValue({ data: {} })
  check = vi.fn(async () => ({ ok: true, refusals: [], agents: [], message: 'Ready to save.' }))
  vi.useFakeTimers()
})
afterEach(() => { vi.useRealTimers(); setReader(null) })

async function settle() {
  await flushPromises()
  await vi.advanceTimersByTimeAsync(600)
  await flushPromises()
}
async function visit(slug) {
  route.params = { slug }
  const w = mount(WorkflowForm, { global: { stubs } })
  await settle()
  return w
}
async function save(w) {
  await w.get('[data-testid="wf-form-save"]').trigger('click')
  await flushPromises()
}

describe('the change form prefills from this visit\'s own read (trinity#5252 must-fix 4)', () => {
  it('edit Alpha, leave, edit Beta: Beta\'s page shows Beta and Save writes Beta', async () => {
    // Each read resolves only after a tick, as the network does.
    setReader({
      catalog: async () => CATALOG,
      check,
      form: (slug) => new Promise((r) => setTimeout(() => r(slug === 'alpha' ? ALPHA : BETA), 50)),
    })
    const a = await visit('alpha')
    expect(a.get('[data-testid="wf-form-name"]').element.value).toBe('Alpha')
    a.unmount()

    const b = await visit('beta')
    expect(b.get('[data-testid="wf-form-name"]').element.value).toBe('Beta')
    await save(b)
    const last = http.put.mock.calls.at(-1)
    expect(last[0]).toBe(`${B}/wf_B`)
    expect(last[1].name).toBe('Beta')
    expect(last[1].stations.map((s) => s.playbook)).toEqual(['send-note'])
  })

  it('save, reopen Edit on the same workflow: the page shows the saved change, so a second save keeps it', async () => {
    let saved = ALPHA
    setReader({
      catalog: async () => CATALOG,
      check,
      form: () => new Promise((r) => setTimeout(() => r(saved), 50)),
    })
    const first = await visit('alpha')
    await first.get('[data-testid="wf-form-step-toggle"]').trigger('click')
    await first.get('[data-testid="wf-form-step-instructions"]').setValue('Keep it short.')
    await settle()
    await save(first)
    expect(http.put.mock.calls.at(-1)[1].stations[0].instructions).toBe('Keep it short.')
    // The server now holds the change.
    saved = FORM('wf_A', 'alpha', 'Alpha', [station('draft', 'draft-note', 'Keep it short.')])
    first.unmount()

    const again = await visit('alpha')
    await again.get('[data-testid="wf-form-name"]').setValue('Alpha 2')
    await settle()
    await save(again)
    const last = http.put.mock.calls.at(-1)
    expect(last[1].name).toBe('Alpha 2')
    expect(last[1].stations[0].instructions).toBe('Keep it short.')
  })
})
