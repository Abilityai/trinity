// @vitest-environment jsdom
/**
 * trinity-enterprise#1639 / #1554 — the workflows store's run page and
 * Measures readers: the four reads go to the module's routes with their query
 * (latest, values, days, version), each slot reduces through viewState, the
 * Approve / Reject / Retry / Cancel actions post to the existing routes with
 * the run id the body carries, a refused value read says so plainly, and an
 * open page's loader re-runs on a heard change and on the 30-second poll.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'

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

import {
  useWorkflowsStore, setReader, follow, POLL_MS, DEBOUNCE_MS, RECORD_LATEST, VALUES_REFUSED,
} from '../../src/stores/workflows'
import { viewState } from '../../src/utils/loadingState'

const B = '/api/enterprise/workflows'
const RUN = {
  id: 'run-id-9', label: 'Run 9', state: 'running', state_text: 'Running', workflow: { name: 'Release note' },
  steps: [{ station_key: 'a', state: 'accepted' }],
  page_steps: [{ key: 'a', state: 'accepted' }, { key: 'b', state: 'awaiting_approval' }],
  header: { started_by_text: 'Started by hand.' }, may: { approve: true }, may_text: {}, stop_line: null,
}

beforeEach(() => {
  setActivePinia(createPinia())
  setReader(null)
  http.get.mockReset()
  http.post.mockReset()
  http.get.mockImplementation(async (url, cfg) => {
    if (url.endsWith('/runs/9')) return { data: RUN }
    if (url.endsWith('/runs/9/events')) return { data: { events: [{ id: 1, text: 'The run started by hand.' }], total: 1 } }
    if (url.endsWith('/steps/b')) return { data: { name: 'Approve', given_text: 'Given nothing.', values: cfg?.params?.values } }
    if (url.endsWith('/measures')) return { data: { days: cfg?.params?.days, steps: [{ key: 'a' }] } }
    return { data: { name: 'Release note', steps: [{ key: 'a' }, { key: 'b', after: ['a'] }, { key: 'c', after: ['b'] }] } }
  })
})
afterEach(() => vi.useRealTimers())

describe('the four reads', () => {
  it('run, events (latest), step (values) and measures (days, version) hit the module routes', async () => {
    const s = useWorkflowsStore()
    await s.loadRun('rn', 9)
    await s.loadEvents('rn', 9)
    await s.loadStep('rn', 9, 'b')
    await s.loadMeasures('rn', 7, '2')
    const calls = http.get.mock.calls.map((c) => [c[0], c[1]?.params || null])
    expect(calls).toEqual(expect.arrayContaining([
      [`${B}/by-slug/rn/runs/9`, null],
      [`${B}/by-slug/rn/runs/9/events`, { latest: RECORD_LATEST }],
      [`${B}/by-slug/rn/runs/9/steps/b`, {}],
      [`${B}/by-slug/rn/measures`, { days: 7, version: '2' }],
    ]))
    expect(s.run.data.pageSteps).toHaveLength(2)
    expect(s.run.data.states).toEqual({ a: 'done', b: 'waiting', c: 'not_started' })
    expect(viewState({ ...s.events, count: s.events.data.events.length }).state).toBe('ready')
    expect(viewState({ ...s.measures, count: s.measures.data.steps.length }).state).toBe('ready')

    await s.loadEvents('rn', 9, true)
    expect(http.get.mock.calls.at(-1)).toEqual([`${B}/by-slug/rn/runs/9/events`, { params: {} }])
    expect(s.eventsFull).toBe(true)
  })

  it('a failed first read is failed with the server sentence; a failed refresh is stale', async () => {
    const s = useWorkflowsStore()
    setReader({ measures: () => Promise.reject({ response: { data: { detail: { code: 'days_invalid', message: 'days is a number from 1 to 365.' } } } }) })
    await s.loadMeasures('rn', 0)
    expect(viewState({ ...s.measures, count: 0 }).state).toBe('failed')
    expect(s.measures.error).toBe('days is a number from 1 to 365.')
    setReader({ measures: async () => ({ steps: [{ key: 'a' }] }) })
    await s.loadMeasures('rn', 0)
    setReader({ measures: () => Promise.reject(new Error('down')) })
    await s.loadMeasures('rn', 0)
    const v = viewState({ ...s.measures, count: 1 })
    expect(v.state).toBe('ready')
    expect(v.stale).toBe(true)
  })

  it('asking for values the person may not read resolves to the plain refusal', async () => {
    const s = useWorkflowsStore()
    await s.loadStep('rn', 9, 'b')
    setReader({ step: (_s, _r, _k, values) => (values ? Promise.reject({ response: { status: 404, data: { detail: { code: 'run_not_found', message: 'Run not found.' } } } }) : {}) })
    const res = await s.loadStep('rn', 9, 'b', true)
    expect(res).toEqual({ ok: false, message: VALUES_REFUSED })
    expect(s.step.data.name).toBe('Approve') // the sentences stay on screen
  })
})

describe('the run actions', () => {
  it('post to the existing routes with the run id and re-read', async () => {
    const s = useWorkflowsStore()
    await s.loadRun('rn', 9)
    http.post.mockResolvedValue({ data: {} })
    expect((await s.runAct('approve', { stepKey: 'b' })).ok).toBe(true)
    await s.runAct('reject', { stepKey: 'b' })
    await s.runAct('retry', { acknowledged: true })
    await s.runAct('cancel')
    expect(http.post.mock.calls.map((c) => [c[0], c[1]])).toEqual([
      [`${B}/runs/run-id-9/steps/b/approve`, {}],
      [`${B}/runs/run-id-9/steps/b/reject`, {}],
      [`${B}/runs/run-id-9/retry`, { acknowledge_may_have_acted: true }],
      [`${B}/runs/run-id-9/cancel`, {}],
    ])
  })

  it('a refusal carries the server sentence; approve without a step is refused locally', async () => {
    const s = useWorkflowsStore()
    await s.loadRun('rn', 9)
    http.post.mockRejectedValue({ response: { data: { detail: { code: 'stop_already_decided', message: 'Someone already decided this stop.' } } } })
    expect(await s.runAct('cancel')).toEqual({ ok: false, message: 'Someone already decided this stop.' })
    expect((await s.runAct('approve')).ok).toBe(false)
  })
})

describe('following', () => {
  it('a heard change and the 30-second poll re-run the open page loader', async () => {
    vi.useFakeTimers()
    const s = useWorkflowsStore()
    const load = vi.fn()
    const stop = follow(load)
    s.onWorkflowChanged({ workflow_id: 'w1', run_id: 'run-id-9' })
    vi.advanceTimersByTime(DEBOUNCE_MS)
    expect(load).toHaveBeenCalledTimes(1)
    vi.advanceTimersByTime(POLL_MS)
    expect(load).toHaveBeenCalledTimes(2)
    stop()
    vi.advanceTimersByTime(POLL_MS)
    expect(load).toHaveBeenCalledTimes(2)
  })
})
