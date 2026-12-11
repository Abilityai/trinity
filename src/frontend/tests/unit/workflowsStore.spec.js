// @vitest-environment jsdom
/**
 * trinity-enterprise#1551 — the workflows store: the five reads go to the
 * module's routes, each slot reduces through viewState (loading / empty /
 * failed / stale), Start / Pause / Resume post to the module's routes and
 * carry the server's sentence on a refusal, and an open page re-reads
 * (debounced) on a heard change and every 30 seconds.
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

import { useWorkflowsStore, setReader, follow, POLL_MS, DEBOUNCE_MS } from '../../src/stores/workflows'
import { viewState } from '../../src/utils/loadingState'

const B = '/api/enterprise/workflows'

beforeEach(() => {
  setActivePinia(createPinia())
  setReader(null)
  http.get.mockReset()
  http.post.mockReset()
})
afterEach(() => vi.useRealTimers())

describe('the five reads', () => {
  it('list, overview, board (open + ended), setup and a run hit the module routes', async () => {
    http.get.mockImplementation(async (url, cfg) => {
      if (url === B) return { data: { workflows: [{ name: 'Release note' }] } }
      if (url.endsWith('/runs/44')) return { data: { label: 'Run 44', workflow: { name: 'Release note' }, steps: [{ station_key: 'a', state: 'accepted' }] } }
      if (url.endsWith('/runs')) return { data: { runs: [{ label: cfg.params.state }], queue_text: 'Runs wait here when more than 5 are open.' } }
      if (url.endsWith('/setup')) return { data: { name: 'Release note', plain_words: ['x'] } }
      return { data: { id: 'w1', name: 'Release note', steps: [{ key: 'a', name: 'A' }, { key: 'b', name: 'B', after: ['a'] }] } }
    })
    const s = useWorkflowsStore()
    await s.loadList()
    await s.loadWorkflow('rn')
    await s.loadBoard('rn')
    await s.loadSetup('rn')
    await s.loadRun('rn', 44)
    const urls = http.get.mock.calls.map((c) => c[0] + (c[1]?.params ? `?${c[1].params.state}` : ''))
    expect(urls).toEqual(expect.arrayContaining([
      B, `${B}/by-slug/rn`, `${B}/by-slug/rn/runs?open`, `${B}/by-slug/rn/runs?ended`,
      `${B}/by-slug/rn/setup`, `${B}/by-slug/rn/runs/44`,
    ]))
    expect(s.list.data.workflows[0].name).toBe('Release note')
    expect(s.board.data).toEqual({ open: [{ label: 'open' }], ended: [{ label: 'ended' }], queue_text: 'Runs wait here when more than 5 are open.' })
    expect(s.run.data.title).toBe('Run 44')
    expect(s.run.data.states).toEqual({ a: 'done', b: 'not_started' })
    expect(viewState({ ...s.setup, count: 1 }).state).toBe('ready')
  })

  it('a failed first load is failed with the server sentence; a failed refresh is stale', async () => {
    http.get.mockRejectedValueOnce({ response: { data: { detail: { code: 'workflow_not_found', message: 'Workflow not found.' } } } })
    const s = useWorkflowsStore()
    await s.loadWorkflow('rn')
    expect(viewState(s.workflow)).toEqual({ state: 'failed', stale: false })
    expect(s.workflow.error).toBe('Workflow not found.')

    http.get.mockResolvedValueOnce({ data: { workflows: [] } })
    await s.loadList()
    expect(viewState({ ...s.list, count: s.list.data.workflows.length }).state).toBe('empty')
    http.get.mockRejectedValueOnce(new Error('down'))
    await s.loadList()
    expect(viewState({ ...s.list, count: 0 })).toEqual({ state: 'empty', stale: true })
  })
})

describe('Start, Pause, Resume', () => {
  it('post to the module routes by the workflow id; a refusal returns the server sentence', async () => {
    setReader({ workflow: async () => ({ id: 'w1', name: 'R', steps: [] }) })
    const s = useWorkflowsStore()
    await s.loadWorkflow('rn')
    http.post.mockResolvedValue({ data: {} })
    expect(await s.act('start')).toEqual({ ok: true, message: '', run: null })
    expect(await s.act('pause')).toEqual({ ok: true, message: '', run: null })
    expect(await s.act('resume')).toEqual({ ok: true, message: '', run: null })
    expect(http.post.mock.calls.map((c) => c[0])).toEqual([`${B}/w1/runs`, `${B}/w1/pause`, `${B}/w1/resume`])
    http.post.mockRejectedValueOnce({ response: { status: 403, data: { detail: { code: 'x_refused', message: 'Only a person may start a run.' } } } })
    expect(await s.act('start')).toEqual({ ok: false, message: 'Only a person may start a run.' })
  })
})

describe('following an open page', () => {
  it('re-reads once, debounced, after changes are heard, and every 30 seconds; stops on unfollow', async () => {
    vi.useFakeTimers()
    const s = useWorkflowsStore()
    const load = vi.fn()
    const stop = follow(load)
    s.onWorkflowChanged({ workflow_id: 'w1', run_id: 'r1' })
    s.onWorkflowChanged({ workflow_id: 'w1', run_id: 'r2' })
    expect(load).not.toHaveBeenCalled()
    vi.advanceTimersByTime(DEBOUNCE_MS)
    expect(load).toHaveBeenCalledTimes(1)
    expect(s.changes).toBe(2)
    vi.advanceTimersByTime(POLL_MS)
    expect(load).toHaveBeenCalledTimes(2)
    stop()
    vi.advanceTimersByTime(POLL_MS * 2)
    s.onWorkflowChanged({ workflow_id: 'w1' })
    vi.advanceTimersByTime(DEBOUNCE_MS)
    expect(load).toHaveBeenCalledTimes(2)
  })
})
