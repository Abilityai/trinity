// @vitest-environment jsdom
/**
 * trinity-enterprise#1549 review (trinity#5252, must-fix 7): the start dialog
 * starts only the run a person asked for. Enter on Cancel (or any button) is
 * not a start; Enter in a field still is; a start in flight takes no second
 * one; and every start carries an Idempotency-Key, the same one for every try
 * from one dialog, so a retry after a lost answer is replayed by the server
 * instead of starting a second run.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises, RouterLinkStub } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { reactive } from 'vue'

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
vi.mock('axios', () => {
  const inst = {
    get: (...a) => http.get(...a),
    post: (...a) => http.post(...a),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    defaults: { headers: { common: {} } },
  }
  return { default: { ...inst, create: () => inst } }
})
globalThis.ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} }
const route = reactive({ params: { slug: 'brief-x1' } })
vi.mock('vue-router', async (orig) => ({ ...(await orig()), useRoute: () => route }))

import WorkflowDetail from '../../src/views/enterprise/workflows/WorkflowDetail.vue'
import { setReader } from '../../src/stores/workflows'

const stubs = { NavBar: true, 'router-link': RouterLinkStub, RouterLink: RouterLinkStub, teleport: true }
const STEP = { key: 'st_draft', name: 'Draft', agent: 'ruby', playbook: 'Draft', kind: 'ai', kind_label: 'AI',
  kind_text: 'x', after: [], after_names: [], approval: null, irreversible: false, irreversible_text: null, open_runs: 0 }
const OVERVIEW = (start_fields) => ({
  id: 'wf-id-1', slug: 'brief-x1', name: 'Weekly brief', status: 'active', status_text: 'Active', version_no: 1,
  steps: [STEP], start_fields, summary_text: '1 step.', tiles: [], schedule_text: '', limits_text: '',
  may: { start: true, pause: false, resume: false }, recent_runs: [],
})
const FIELDS = [{ name: 'topic', type: 'string', label: 'Topic' }]
const URL = '/api/enterprise/workflows/wf-id-1/runs'
const starts = () => http.post.mock.calls.filter((c) => c[0] === URL)
const keyOf = (call) => call[2]?.headers?.['Idempotency-Key']

const startButton = (w) => w.get('[data-testid="workflow-actions"]').findAll('button').find((b) => b.text() === 'Start a run')
const dialog = (w) => w.get('[data-testid="workflow-start-dialog"]')

async function openDialog() {
  setReader({ workflow: async () => OVERVIEW(FIELDS) })
  const w = mount(WorkflowDetail, { global: { stubs }, attachTo: document.body })
  await flushPromises()
  await startButton(w).trigger('click')
  await flushPromises()
  await dialog(w).get('[data-testid="workflow-start-field-topic"]').setValue('Pricing')
  return w
}

beforeEach(() => {
  setActivePinia(createPinia())
  http.get.mockReset()
  http.post.mockReset()
  document.body.innerHTML = ''
})

describe('the start dialog starts only the run asked for (trinity#5252 must-fix 7)', () => {
  it('Enter on Cancel, or on Start\'s neighbour buttons, starts nothing', async () => {
    const w = await openDialog()
    await dialog(w).get('[data-testid="workflow-start-cancel"]').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(starts()).toHaveLength(0)
  })

  it('Enter in a field still starts the run', async () => {
    http.post.mockResolvedValue({ data: { run: { run_no: 7 } } })
    const w = await openDialog()
    await dialog(w).get('[data-testid="workflow-start-field-topic"]').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(starts()).toHaveLength(1)
    expect(starts()[0][1]).toEqual({ fields: { topic: 'Pricing' } })
  })

  it('three Enters and a click while the start is in flight send one start', async () => {
    let answer
    http.post.mockImplementation((url) => (url === URL ? new Promise((r) => (answer = r)) : Promise.resolve({ data: {} })))
    const w = await openDialog()
    const field = dialog(w).get('[data-testid="workflow-start-field-topic"]')
    await field.trigger('keydown', { key: 'Enter' })
    await field.trigger('keydown', { key: 'Enter' })
    await field.trigger('keydown', { key: 'Enter' })
    await dialog(w).get('[data-testid="workflow-start-submit"]').trigger('click')
    expect(starts()).toHaveLength(1)
    answer({ data: { run: { run_no: 8 } } })
    await flushPromises()
    expect(starts()).toHaveLength(1)
  })

  it('every try from one dialog carries the same Idempotency-Key; a new dialog a new one', async () => {
    const lost = Object.assign(new Error('Network Error'), { isAxiosError: true })
    http.post.mockRejectedValueOnce(lost).mockResolvedValueOnce({ data: { run: { run_no: 9 } } })
    const w = await openDialog()
    await dialog(w).get('[data-testid="workflow-start-submit"]').trigger('click')
    await flushPromises()
    await dialog(w).get('[data-testid="workflow-start-submit"]').trigger('click')
    await flushPromises()
    const [first, retry] = starts()
    expect(keyOf(first)).toBeTruthy()
    expect(keyOf(retry)).toBe(keyOf(first))

    http.post.mockResolvedValueOnce({ data: { run: { run_no: 10 } } })
    await startButton(w).trigger('click')
    await flushPromises()
    await dialog(w).get('[data-testid="workflow-start-field-topic"]').setValue('Costs')
    await dialog(w).get('[data-testid="workflow-start-submit"]').trigger('click')
    await flushPromises()
    expect(keyOf(starts()[2])).toBeTruthy()
    expect(keyOf(starts()[2])).not.toBe(keyOf(first))
  })

  it('a start with no fields carries a key too, and a second click in flight sends nothing', async () => {
    let answer
    http.post.mockImplementation(() => new Promise((r) => (answer = r)))
    setReader({ workflow: async () => OVERVIEW([]) })
    const w = mount(WorkflowDetail, { global: { stubs }, attachTo: document.body })
    await flushPromises()
    await startButton(w).trigger('click')
    await startButton(w).trigger('click')
    expect(starts()).toHaveLength(1)
    expect(keyOf(starts()[0])).toBeTruthy()
    answer({ data: { run: { run_no: 11 } } })
    await flushPromises()
  })
})
