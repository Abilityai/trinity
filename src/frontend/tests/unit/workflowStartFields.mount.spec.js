// @vitest-environment jsdom
/**
 * trinity-enterprise#1551 round 4 — "Start a run" asks for what the workflow
 * needs. With `start_fields` on the overview it opens a dialog (BaseModal):
 * one labelled, required input per field, Start and Cancel; the values go out
 * as the start's `fields`; a refusal shows the server's sentence in the
 * dialog. With no fields it starts at once. After a start the page offers
 * "Open Run N" and reloads the overview (Recent runs).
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
const mountView = () => mount(WorkflowDetail, { global: { stubs }, attachTo: document.body })

const STEP = { key: 'st_draft', name: 'Draft', agent: 'ruby', playbook: 'Draft', kind: 'ai', kind_label: 'AI',
  kind_text: 'x', after: [], after_names: [], approval: null, irreversible: false, irreversible_text: null, open_runs: 0 }
const RUN = (no) => ({ id: `run-id-${no}`, run_no: no, label: `Run ${no}`, state: 'running', state_text: 'Running',
  started_by_email: 'dana@example.com', started_by_text: null, started_at: '2026-12-01T09:00:00Z', seconds_text: '1s',
  at_step: null, ended_at_step: null })
const FIELDS = [
  { name: 'dry_run', type: 'boolean', label: 'Dry run' },
  { name: 'topic', type: 'string', label: 'Topic' },
  { name: 'week_no', type: 'integer', label: 'Week no' },
]
const OVERVIEW = (start_fields, recent = [RUN(44)]) => ({
  id: 'wf-id-1', slug: 'brief-x1', name: 'Weekly brief', status: 'active', status_text: 'Active', version_no: 1,
  steps: [STEP], start_fields, summary_text: '1 step.', tiles: [], schedule_text: '', limits_text: '',
  may: { start: true, pause: false, resume: false }, recent_runs: recent,
})

const startButton = (w) => w.get('[data-testid="workflow-actions"]').findAll('button').find((b) => b.text() === 'Start a run')

beforeEach(() => {
  setActivePinia(createPinia())
  http.get.mockReset()
  http.post.mockReset()
  document.body.innerHTML = ''
})

describe('Start a run asks for the start fields', () => {
  it('no fields: no dialog, the start posts at once', async () => {
    setReader({ workflow: async () => OVERVIEW([]) })
    http.post.mockResolvedValueOnce({ data: { run: { run_no: 45 } } })
    const w = mountView()
    await flushPromises()
    await startButton(w).trigger('click')
    await flushPromises()
    expect(w.find('[data-testid="workflow-start-dialog"]').exists()).toBe(false)
    expect(http.post).toHaveBeenCalledTimes(1)
    expect(http.post.mock.calls[0][0]).toBe('/api/enterprise/workflows/wf-id-1/runs')
    w.unmount()
  })

  it('fields: a dialog with one labelled input per field, typed, and nothing posted yet', async () => {
    setReader({ workflow: async () => OVERVIEW(FIELDS) })
    const w = mountView()
    await flushPromises()
    await startButton(w).trigger('click')
    await flushPromises()
    const d = { get: (q) => w.get('[data-testid="workflow-start-dialog"]').get(q), find: (q) => w.get('[data-testid="workflow-start-dialog"]').find(q), text: () => w.get('[data-testid="workflow-start-dialog"]').text() }
    expect(http.post).not.toHaveBeenCalled()
    const topic = d.get('[data-testid="workflow-start-field-topic"]')
    const week = d.get('[data-testid="workflow-start-field-week_no"]')
    const dry = d.get('[data-testid="workflow-start-field-dry_run"]')
    expect(topic.attributes('type')).toBe('text')
    expect(week.attributes('type')).toBe('number')
    expect(dry.attributes('type')).toBe('checkbox')
    expect(d.text()).toContain('Topic')
    expect(d.text()).toContain('Week no')
    expect(d.text()).toContain('Dry run')
    expect(d.find(`label[for="${topic.attributes('id')}"]`).text()).toBe('Topic')
    expect(d.get('[data-testid="workflow-start-submit"]').text()).toBe('Start')
    await d.get('[data-testid="workflow-start-cancel"]').trigger('click')
    await flushPromises()
    expect(w.find('[data-testid="workflow-start-dialog"]').exists()).toBe(false)
    expect(http.post).not.toHaveBeenCalled()
    w.unmount()
  })

  it('every field is required: an empty one blocks the start and says which', async () => {
    setReader({ workflow: async () => OVERVIEW(FIELDS) })
    const w = mountView()
    await flushPromises()
    await startButton(w).trigger('click')
    await flushPromises()
    const d = { get: (q) => w.get('[data-testid="workflow-start-dialog"]').get(q), find: (q) => w.get('[data-testid="workflow-start-dialog"]').find(q), text: () => w.get('[data-testid="workflow-start-dialog"]').text() }
    expect(d.get('[data-testid="workflow-start-field-topic"]').attributes('required')).toBeDefined()
    await d.get('[data-testid="workflow-start-field-week_no"]').setValue('12')
    await d.get('[data-testid="workflow-start-submit"]').trigger('click')
    await flushPromises()
    expect(http.post).not.toHaveBeenCalled()
    expect(d.get('[data-testid="workflow-start-refusal"]').text()).toBe('Fill in Topic.')
    w.unmount()
  })

  it('sends the values as fields, then offers Open Run N and reloads Recent runs', async () => {
    let calls = 0
    setReader({ workflow: async () => (++calls === 1 ? OVERVIEW(FIELDS) : OVERVIEW(FIELDS, [RUN(45), RUN(44)])) })
    http.post.mockResolvedValueOnce({ data: { run: { run_no: 45 } } })
    const w = mountView()
    await flushPromises()
    await startButton(w).trigger('click')
    await flushPromises()
    const d = { get: (q) => w.get('[data-testid="workflow-start-dialog"]').get(q), find: (q) => w.get('[data-testid="workflow-start-dialog"]').find(q), text: () => w.get('[data-testid="workflow-start-dialog"]').text() }
    await d.get('[data-testid="workflow-start-field-topic"]').setValue('Pricing')
    await d.get('[data-testid="workflow-start-field-week_no"]').setValue('12')
    await d.get('[data-testid="workflow-start-field-dry_run"]').setValue(true)
    await d.get('[data-testid="workflow-start-submit"]').trigger('click')
    await flushPromises()
    expect(http.post.mock.calls[0][0]).toBe('/api/enterprise/workflows/wf-id-1/runs')
    expect(http.post.mock.calls[0][1]).toEqual({ fields: { topic: 'Pricing', week_no: 12, dry_run: true } })
    expect(w.find('[data-testid="workflow-start-dialog"]').exists()).toBe(false)
    const open = w.get('[data-testid="workflow-start-opened"]')
    expect(open.text()).toBe('Open Run 45')
    expect(open.findComponent(RouterLinkStub).props('to')).toBe('/enterprise/workflows/brief-x1/runs/45')
    expect(w.get('[data-testid="workflow-recent-runs"]').text()).toContain('Run 45')
    w.unmount()
  })

  it('a refusal shows the server sentence in the dialog, which stays open', async () => {
    setReader({ workflow: async () => OVERVIEW(FIELDS) })
    http.post.mockRejectedValueOnce({ response: { status: 422, data: { detail: { code: 'trigger_fields_too_large', message: 'fields may be at most 16384 bytes.' } } } })
    const w = mountView()
    await flushPromises()
    await startButton(w).trigger('click')
    await flushPromises()
    const d = { get: (q) => w.get('[data-testid="workflow-start-dialog"]').get(q), find: (q) => w.get('[data-testid="workflow-start-dialog"]').find(q), text: () => w.get('[data-testid="workflow-start-dialog"]').text() }
    await d.get('[data-testid="workflow-start-field-topic"]').setValue('Pricing')
    await d.get('[data-testid="workflow-start-field-week_no"]').setValue('12')
    await d.get('[data-testid="workflow-start-submit"]').trigger('click')
    await flushPromises()
    expect(http.post.mock.calls[0][1]).toEqual({ fields: { topic: 'Pricing', week_no: 12, dry_run: false } })
    expect(w.get('[data-testid="workflow-start-refusal"]').text()).toBe('fields may be at most 16384 bytes.')
    expect(w.text()).not.toContain('trigger_fields_too_large')
    expect(w.find('[data-testid="workflow-refusal"]').exists()).toBe(false)
    w.unmount()
  })
})
