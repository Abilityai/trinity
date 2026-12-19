// @vitest-environment jsdom
/**
 * trinity-enterprise#1549 review (trinity#5252, must-fix 6, the part the form
 * owns): "Only when <result> is <value>" sends the value as the result's own
 * type. The runner compares the stored JSON with `==`, so a boolean or number
 * result never equals the text "true" / "3": the step was always skipped and
 * the run still completed.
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
const LIMITS = {
  defaults: { open_runs: 3, waiting_approvals: 2, starts: { count: 10, per: 'hour' } },
  ceilings: { open_runs: 50, waiting_approvals: 50, starts: { hour: 120, day: 1000 } },
}
const pb = (name, results = []) => ({ name, description: `Does ${name}.`, script: false, argument_hint: null, parameters: [], results, gated: false, selectable: true, message: null })
const CATALOG = {
  agents: [{ name: 'ruby', is_owner: true, running: true, agreement: 'yours', decider: null, agreement_message: 'Your agent.',
    playbooks: [
      pb('triage', [{ name: 'approved', type: 'boolean' }, { name: 'count', type: 'integer' }, { name: 'score', type: 'number' }, { name: 'kind', type: 'string' }]),
      pb('send-note'),
    ] }],
  limits: LIMITS,
  examples: [],
}
const DEF = {
  slug: 'mail', name: 'Mail', stop_owner: null,
  stations: [
    { key: 'triage', agent: 'ruby', playbook: 'triage', after: [], when: null, inputs: {}, outputs: {}, check: null },
    { key: 'send', agent: 'ruby', playbook: 'send-note', after: ['triage'], when: null, inputs: {}, outputs: {}, check: null },
  ],
}
const FORM = (def = DEF) => ({
  workflow: { id: 'wf_M', slug: 'mail', name: 'Mail' },
  version: { id: 'wfv_1', version_no: 1 },
  definition: def,
  limits: { open_runs: 4, waiting_approvals: 2, starts: { count: 10, per: 'hour' } },
  limit_numbers: LIMITS, editable: true, reason: null, message: null,
})

beforeEach(() => {
  setActivePinia(createPinia())
  route.params = { slug: 'mail' }
  http.put.mockReset()
  http.put.mockResolvedValue({ data: {} })
  vi.useFakeTimers()
})
afterEach(() => { vi.useRealTimers(); setReader(null) })

async function settle() {
  await flushPromises()
  await vi.advanceTimersByTimeAsync(600)
  await flushPromises()
}
async function sentWhen(field, typed, def = DEF) {
  setReader({ catalog: async () => CATALOG, form: async () => FORM(def), check: async () => ({ ok: true, refusals: [], agents: [], message: 'Ready.' }) })
  const w = mount(WorkflowForm, { global: { stubs } })
  await settle()
  await w.findAll('[data-testid="wf-form-step-toggle"]')[1].trigger('click')
  const toggle = w.get('[data-testid="wf-form-step-when-toggle"]')
  if (toggle.attributes('aria-checked') !== 'true') await toggle.trigger('click')
  const sel = w.get('[data-testid="wf-form-step-when-field"]')
  const opt = sel.findAll('option').find((o) => o.element.value.endsWith(`|${field}`))
  await sel.setValue(opt.element.value)
  await w.get('[data-testid="wf-form-step-when-equals"]').setValue(typed)
  await settle()
  await w.get('[data-testid="wf-form-save"]').trigger('click')
  await flushPromises()
  return http.put.mock.calls.at(-1)[1].stations[1].when
}

describe('"Only when" sends the value as the result\'s type (trinity#5252 must-fix 6)', () => {
  it('a yes/no result: "yes" and "true" go as true, "no" as false', async () => {
    expect(await sentWhen('approved', 'yes')).toEqual({ field: 'approved', equals: true })
    expect(await sentWhen('approved', 'True')).toEqual({ field: 'approved', equals: true })
    expect(await sentWhen('approved', 'no')).toEqual({ field: 'approved', equals: false })
  })

  it('a whole-number result goes as a number, a number result as a number', async () => {
    expect(await sentWhen('count', '3')).toEqual({ field: 'count', equals: 3 })
    expect(await sentWhen('score', '0.5')).toEqual({ field: 'score', equals: 0.5 })
  })

  it('a text result stays text, even when it reads as a number', async () => {
    expect(await sentWhen('kind', 'news')).toEqual({ field: 'kind', equals: 'news' })
    expect(await sentWhen('kind', '3')).toEqual({ field: 'kind', equals: '3' })
  })

  it('a saved typed condition read back and left alone goes back with its type', async () => {
    const def = JSON.parse(JSON.stringify(DEF))
    def.stations[0].outputs = { approved: 'boolean' }
    def.stations[1].when = { field: 'approved', equals: false }
    setReader({ catalog: async () => CATALOG, form: async () => FORM(def), check: async () => ({ ok: true, refusals: [], agents: [], message: 'Ready.' }) })
    const w = mount(WorkflowForm, { global: { stubs } })
    await settle()
    await w.get('[data-testid="wf-form-name"]').setValue('Mail 2')
    await settle()
    await w.get('[data-testid="wf-form-save"]').trigger('click')
    await flushPromises()
    expect(http.put.mock.calls.at(-1)[1].stations[1].when).toEqual({ field: 'approved', equals: false })
  })
})
