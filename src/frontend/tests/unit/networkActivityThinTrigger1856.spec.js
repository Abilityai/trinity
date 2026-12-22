// @vitest-environment jsdom
/**
 * trinity-enterprise#1856 — the live activity event is a trigger.
 *
 * `/ws` sends an `agent_activity` event to everyone who may see the agent, so
 * it no longer carries the run's text: no error, no duration, no schedule
 * name, no previews. The Dashboard timeline takes the state change from the
 * event at once and re-reads the rest over HTTP, which gives each person what
 * their tier may read.
 *
 * Driven through the store's own event handler and its own timeline read.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'
import { flushPromises } from '@vue/test-utils'

const { axiosMock } = vi.hoisted(() => ({
  axiosMock: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}))
vi.mock('axios', () => ({
  default: Object.assign(axiosMock, {
    create: () => ({ ...axiosMock, interceptors: { request: { use() {} }, response: { use() {} } }, defaults: { headers: { common: {} } } }),
    interceptors: { request: { use() {} }, response: { use() {} } },
    defaults: { headers: { common: {} } },
  }),
}))

import { useNetworkStore } from '@/stores/network'

const TIMELINE = '/api/activities/timeline'
const REREAD_MS = 5000
const GAP_MS = 15000 // after one re-read, the next waits this long
const POLL_MS = 60000
const ERROR_TEXT = 'Traceback: the tool printed a file'

let rows
let hidden
const timelineReads = () => axiosMock.get.mock.calls.filter(([url]) => url === TIMELINE).length

// A row as `GET /api/activities/timeline` returns it for a person who may read it.
const row = (id, state, extra = {}) => ({
  id, agent_name: 'researcher', activity_type: 'chat_start', activity_state: state,
  started_at: '2026-12-22T10:00:00Z', related_execution_id: `exec-${id}`, duration_ms: 900,
  triggered_by: 'agent', error: null,
  details: { message_preview: 'the prompt', response_preview: 'the answer' },
  ...extra,
})

// The event as the backend sends it now: identifiers only.
const event = (id, state, details = {}) => ({
  type: 'agent_activity', agent_name: 'researcher', activity_id: id, activity_type: 'chat_start',
  activity_state: state, action: state === 'started' ? 'Processing chat' : 'Completed: chat_start',
  timestamp: '2026-12-22T10:00:00Z', details: { execution_id: `exec-${id}`, triggered_by: 'agent', ...details },
})

let store
beforeEach(async () => {
  vi.useFakeTimers()
  setActivePinia(createPinia())
  localStorage.clear()
  hidden = false
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden })
  rows = [row('act-1', 'started')]
  axiosMock.get.mockReset()
  axiosMock.get.mockImplementation(async (url) => (
    url === TIMELINE ? { data: { activities: rows.map((r) => ({ ...r })) } } : { data: [] }
  ))
  store = useNetworkStore()
  store.setViewMode('timeline', { persist: false }) // the Dashboard's timeline is on screen
  await store.fetchHistoricalCollaborations()
  axiosMock.get.mockClear()
})
afterEach(() => {
  store.stopActivityRefresh()
  vi.useRealTimers()
})

const activity = (id) => store.historicalCollaborations.find((a) => a.activity_id === id)

describe('an activity that ends', () => {
  it('changes state at once and reads its text over HTTP a moment later', async () => {
    rows = [row('act-1', 'failed', { error: ERROR_TEXT })]

    store.handleActivityStatusChange(event('act-1', 'failed'))

    expect(activity('act-1').status).toBe('failed') // the bar turns red now
    expect(activity('act-1').error).toBeNull()
    expect(timelineReads()).toBe(0)

    await vi.advanceTimersByTimeAsync(REREAD_MS)

    expect(timelineReads()).toBe(1)
    expect(activity('act-1')).toMatchObject({
      status: 'failed', error: ERROR_TEXT, duration_ms: 900,
      command_preview: 'the prompt', response_preview: 'the answer',
    })
  })

  it('takes no text from the event, also when an older backend still sends it', () => {
    store.handleActivityStatusChange({
      ...event('act-1', 'failed', { duration_ms: 123, schedule_name: 'nightly' }),
      error: ERROR_TEXT,
    })

    expect(activity('act-1')).toMatchObject({ status: 'failed', error: null, duration_ms: 900 })
  })

  it('re-reads without the Refresh spinner', async () => {
    let answer
    axiosMock.get.mockImplementation((url) => (
      url === TIMELINE ? new Promise((resolve) => { answer = resolve }) : Promise.resolve({ data: [] })
    ))

    store.handleActivityStatusChange(event('act-1', 'completed'))
    await vi.advanceTimersByTimeAsync(REREAD_MS)

    expect(timelineReads()).toBe(1)
    expect(store.isLoadingHistory).toBe(false) // the read is on its way, the rows stay as they are
    expect(activity('act-1').status).toBe('completed')
    answer({ data: { activities: [row('act-1', 'completed')] } })
    await flushPromises()
    expect(store.isLoadingHistory).toBe(false)
  })

  it('keeps the rows on screen when the re-read fails', async () => {
    axiosMock.get.mockRejectedValue(new Error('offline'))

    store.handleActivityStatusChange(event('act-1', 'completed'))
    await vi.advanceTimersByTimeAsync(REREAD_MS)

    expect(timelineReads()).toBe(1)
    expect(activity('act-1').status).toBe('completed')
  })

  it('reads once for a burst of events', async () => {
    for (let i = 0; i < 10; i++) {
      store.handleActivityStatusChange(event(`act-burst-${i}`, 'started'))
      store.handleActivityStatusChange(event(`act-burst-${i}`, 'completed'))
      await vi.advanceTimersByTimeAsync(100)
    }
    await vi.advanceTimersByTimeAsync(REREAD_MS)

    expect(timelineReads()).toBe(1)
  })

  it('reads once more when an event arrives while the read is on its way', async () => {
    let answer
    axiosMock.get.mockImplementation((url) => (
      url === TIMELINE ? new Promise((resolve) => { answer = resolve }) : Promise.resolve({ data: [] })
    ))
    store.handleActivityStatusChange(event('act-1', 'completed'))
    await vi.advanceTimersByTimeAsync(REREAD_MS)
    expect(timelineReads()).toBe(1)

    // A run starts after the server built its answer: the answer does not hold it.
    store.handleActivityStatusChange(event('act-2', 'started'))
    answer({ data: { activities: [row('act-1', 'completed')] } })
    await flushPromises()
    expect(activity('act-2')).toBeUndefined()

    rows = [row('act-2', 'started'), row('act-1', 'completed')]
    axiosMock.get.mockImplementation(async (url) => (
      url === TIMELINE ? { data: { activities: rows } } : { data: [] }
    ))
    await vi.advanceTimersByTimeAsync(GAP_MS)

    expect(timelineReads()).toBe(2)
    expect(activity('act-2').status).toBe('started')
  })

  it('on a busy fleet reads at most once in fifteen seconds', async () => {
    // A run ends every second, for just under a minute.
    for (let second = 0; second < 59; second++) { // the minute poll is not due yet
      store.handleActivityStatusChange(event(`act-busy-${second}`, 'completed'))
      await vi.advanceTimersByTimeAsync(1000)
    }

    // The first read 5 s after the first event, then one each 15 s: 5, 20, 35, 50.
    expect(timelineReads()).toBe(4)
  })

  it('reads 5 s after an event again once the fleet has been quiet', async () => {
    store.handleActivityStatusChange(event('act-1', 'completed'))
    await vi.advanceTimersByTimeAsync(REREAD_MS)
    expect(timelineReads()).toBe(1)

    await vi.advanceTimersByTimeAsync(GAP_MS)
    store.handleActivityStatusChange(event('act-2', 'completed'))
    await vi.advanceTimersByTimeAsync(REREAD_MS)

    expect(timelineReads()).toBe(2)
  })

  it('leaves the Refresh spinner on when it ends during a manual Refresh', async () => {
    const answers = []
    axiosMock.get.mockImplementation((url) => (
      url === TIMELINE ? new Promise((resolve) => { answers.push(resolve) }) : Promise.resolve({ data: [] })
    ))
    store.handleActivityStatusChange(event('act-1', 'completed'))
    await vi.advanceTimersByTimeAsync(REREAD_MS) // the quiet read is on its way
    const manual = store.fetchHistoricalCollaborations() // the person clicks Refresh
    await flushPromises()
    expect(store.isLoadingHistory).toBe(true)

    answers[0]({ data: { activities: [row('act-1', 'completed')] } }) // the quiet read ends first
    await flushPromises()

    expect(store.isLoadingHistory).toBe(true) // the manual one is still on its way
    answers[1]({ data: { activities: [row('act-1', 'completed')] } })
    await manual
    expect(store.isLoadingHistory).toBe(false)
  })
})

describe('the fallback poll', () => {
  it('reads every minute without the Refresh spinner', async () => {
    let answer
    axiosMock.get.mockImplementation((url) => (
      url === TIMELINE ? new Promise((resolve) => { answer = resolve }) : Promise.resolve({ data: [] })
    ))

    await vi.advanceTimersByTimeAsync(POLL_MS)

    expect(timelineReads()).toBe(1)
    expect(store.isLoadingHistory).toBe(false) // on its way, the rows stay as they are
    expect(activity('act-1').status).toBe('started')
    answer({ data: { activities: [row('act-1', 'completed')] } })
    await flushPromises()
    expect(activity('act-1').status).toBe('completed')
    expect(store.isLoadingHistory).toBe(false)
  })
})

describe('an activity that starts', () => {
  it('is drawn from the identifiers in the event, with no read', async () => {
    store.handleActivityStatusChange(event('act-9', 'started', { target_agent: 'writer' }))

    expect(activity('act-9')).toMatchObject({
      source_agent: 'researcher', target_agent: 'writer', execution_id: 'exec-act-9',
      status: 'started', activity_type: 'chat_start', triggered_by: 'agent',
      schedule_name: null, error: null, duration_ms: null,
    })
    await vi.advanceTimersByTimeAsync(REREAD_MS * 2)
    expect(timelineReads()).toBe(0)
  })

  it('takes no schedule name from the event, also when an older backend still sends it', () => {
    store.handleActivityStatusChange(event('act-8', 'started', { schedule_name: 'nightly report' }))

    expect(activity('act-8').schedule_name).toBeNull()
  })
})

describe('when the timeline is not on screen', () => {
  it('does not read on another page (the app-wide socket feeds the same handler)', async () => {
    store.stopActivityRefresh() // the Dashboard is gone

    store.handleActivityStatusChange(event('act-1', 'completed'))
    await vi.advanceTimersByTimeAsync(REREAD_MS * 2)

    expect(activity('act-1').status).toBe('completed')
    expect(timelineReads()).toBe(0)
  })

  it('does not read in the grid view', async () => {
    store.setViewMode('grid', { persist: false })

    store.handleActivityStatusChange(event('act-1', 'completed'))
    await vi.advanceTimersByTimeAsync(REREAD_MS * 2)

    expect(timelineReads()).toBe(0)
  })

  it('does not read when the view is switched before the read is due', async () => {
    store.handleActivityStatusChange(event('act-1', 'completed'))
    store.setViewMode('grid', { persist: false })
    await vi.advanceTimersByTimeAsync(REREAD_MS * 2)

    expect(timelineReads()).toBe(0)
  })

  it('does not read while the tab is in the background', async () => {
    store.handleActivityStatusChange(event('act-1', 'completed'))
    hidden = true
    await vi.advanceTimersByTimeAsync(REREAD_MS)

    expect(timelineReads()).toBe(0)
  })

  it('drops a pending read when the timeline is left', () => {
    store.handleActivityStatusChange(event('act-1', 'completed'))
    const pending = vi.getTimerCount()

    store.stopActivityRefresh()

    expect(vi.getTimerCount()).toBe(pending - 2) // the pending read and the poll
  })
})
