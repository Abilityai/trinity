// @vitest-environment jsdom
/**
 * trinity-enterprise#1872 — ruling 6's workflow and Workspace events are sent
 * at the success point of the store action that does the thing, and not when
 * that action fails. The facade is mocked here: what it does with a call
 * (send only on a measured operator screen) is productAnalytics.spec.js's job.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() }))
const tracked = vi.hoisted(() => vi.fn())
vi.mock('axios', () => {
  const inst = {
    get: (...a) => http.get(...a),
    post: (...a) => http.post(...a),
    put: (...a) => http.put(...a),
    delete: (...a) => http.delete(...a),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    defaults: { headers: { common: {} } },
  }
  return { default: { ...inst, create: () => inst } }
})
vi.mock('@/utils/productAnalytics', () => ({ track: (...a) => tracked(...a) }))

import { useWorkflowsStore, setReader } from '../../src/stores/workflows'
import { useClientPortalStore } from '../../src/stores/clientPortal'

const refused = Object.assign(new Error('refused'), { response: { status: 409, data: { detail: 'No.' } } })
const names = () => tracked.mock.calls.map((c) => c[0])

beforeEach(() => {
  setActivePinia(createPinia())
  setReader(null)
  for (const f of Object.values(http)) f.mockReset()
  tracked.mockReset()
})

describe('workflows', () => {
  it('workflow_created after the declare succeeds, not when it is refused', async () => {
    const s = useWorkflowsStore()
    http.post.mockRejectedValueOnce(refused)
    expect((await s.createWorkflow({})).ok).toBe(false)
    expect(names()).toEqual([])
    http.post.mockResolvedValueOnce({ data: { workflow: { id: 'wf_1' } } })
    expect((await s.createWorkflow({})).ok).toBe(true)
    expect(tracked.mock.calls).toEqual([['workflow_created']])
  })

  it('workflow_run_started after a start succeeds; pause/resume are not starts', async () => {
    const s = useWorkflowsStore()
    s.workflow.data = { id: 'wf_1' }
    http.post.mockRejectedValueOnce(refused)
    expect((await s.act('start')).ok).toBe(false)
    http.post.mockResolvedValue({ data: { run: { run_no: 1 } } })
    await s.act('pause')
    await s.act('start')
    expect(tracked.mock.calls).toEqual([['workflow_run_started']])
  })

  it.each([['approve', 'approved'], ['reject', 'rejected']])('%s → workflow_approval_decided %s', async (verb, decision) => {
    const s = useWorkflowsStore()
    s.run.data = { id: 'run_1' }
    http.post.mockRejectedValueOnce(refused)
    expect((await s.runAct(verb, { stepKey: 'k' })).ok).toBe(false)
    expect(names()).toEqual([])
    http.post.mockResolvedValueOnce({ data: {} })
    expect((await s.runAct(verb, { stepKey: 'k' })).ok).toBe(true)
    expect(tracked.mock.calls).toEqual([['workflow_approval_decided', { decision }]])
  })

  it('a retry or cancel is not an approval decision', async () => {
    const s = useWorkflowsStore()
    s.run.data = { id: 'run_1' }
    http.post.mockResolvedValue({ data: {} })
    await s.runAct('retry')
    await s.runAct('cancel')
    expect(names()).toEqual([])
  })

  it.each([
    ['running', 'completed', 'finished'],
    ['running', 'failed', 'failed'],
    ['stopped', 'rejected', 'failed'],
  ])('workflow_run_ended once, when a watched run goes %s → %s', async (from, to, outcome) => {
    const states = [from, to, to]
    setReader({ run: async () => ({ state: states.shift() }) })
    const s = useWorkflowsStore()
    await s.loadRun('wf', 1)
    await s.loadRun('wf', 1)
    await s.loadRun('wf', 1)
    expect(tracked.mock.calls).toEqual([['workflow_run_ended', { outcome }]])
  })

  it('a run that was already over when opened, a cancel, or a stop is not reported', async () => {
    for (const seq of [['completed', 'completed'], ['running', 'cancelled'], ['running', 'stopped'], ['cancelled', 'completed']]) {
      setReader({ run: async () => ({ state: seq.shift() }) })
      const s = useWorkflowsStore()
      s.runRef = null
      await s.loadRun('wf', 2)
      await s.loadRun('wf', 2)
    }
    expect(names()).toEqual([])
  })

  it('a different run does not count as the watched one ending', async () => {
    const states = ['running', 'completed']
    setReader({ run: async () => ({ state: states.shift() }) })
    const s = useWorkflowsStore()
    await s.loadRun('wf', 1)
    await s.loadRun('wf', 2)
    expect(names()).toEqual([])
  })
})

describe('the Workspace store', () => {
  it.each([
    ['voice_started', (s) => s.startWorkspaceVoice('a', 'ps_1'), 'post'],
    ['canvas_opened', (s) => s.fetchAgentCanvas('a', 'c1'), 'get'],
    ['inbox_item_answered', (s) => s.answerAsk('ask_1', { response: 'yes' }), 'post'],
  ])('%s after the call succeeds, not when it fails', async (event, call, verb) => {
    const s = useClientPortalStore()
    http[verb].mockRejectedValueOnce(refused)
    await expect(call(s)).rejects.toThrow()
    await vi.dynamicImportSettled()
    expect(names()).toEqual([])
    http[verb].mockResolvedValueOnce({ data: { id: 'ask_1', status: 'responded' } })
    await call(s)
    await vi.dynamicImportSettled()
    expect(tracked.mock.calls).toEqual([[event]])
  })
})
