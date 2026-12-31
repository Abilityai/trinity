// @vitest-environment jsdom
/**
 * trinity-enterprise#1401 — the Schedules tab can switch emailed results back
 * on. MOUNTED against the real panel.
 *
 * The server decides whether this viewer may try (`can_email_results`, which
 * folds in the owner tier, a person, an address and whether the instance can
 * deliver); the panel adds no rule of its own. The control names who gets the
 * mail before it is pressed, posts `{ enabled: true }` to the same route the
 * assistant card uses, and the row's state comes only from the list read
 * again afterwards, never from a local flip.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { nextTick } from 'vue'

const server = vi.hoisted(() => ({ get: null, post: null }))
vi.mock('axios', () => {
  const instance = {
    get: vi.fn((...a) => server.get(...a)),
    post: vi.fn((...a) => server.post(...a)),
    delete: vi.fn(async () => ({ data: {} })),
    put: vi.fn(async () => ({ data: {} })),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
  }
  return { default: { ...instance, create: vi.fn(() => instance) } }
})

import axios from 'axios'
import SchedulesPanel from '../../src/components/SchedulesPanel.vue'
import { useAuthStore } from '../../src/stores/auth'

const VIEWER = 'pat.lee@example.net'
const schedule = (id, over = {}) => ({
  id, agent_name: 'fin', name: `Daily digest ${id}`, cron_expression: '0 9 * * *',
  message: 'Summarise', enabled: true, timezone: 'UTC', description: null,
  created_at: '2026-10-01T00:00:00Z', updated_at: '2026-11-01T08:00:00Z',
  last_run_at: null, next_run_at: null, timeout_seconds: 3600, allowed_tools: null, model: null,
  validation_enabled: false, validation_prompt: null, deliver_to_workspace_email: null,
  can_manage_webhook: true, runs_as: 'owner', runs_as_reason: { code: 'creator_owner_tier', message: 'owner' },
  created_by_you: true, created_by: null, can_take_over: false,
  email_results: false, email_results_to_me: false, email_results_error: null, email_results_error_at: null,
  can_email_results: true,
  ...over,
})
const ON = { email_results: true, email_results_to_me: true }

async function flush() {
  for (let i = 0; i < 6; i++) { await nextTick(); await flushPromises() }
}
function deferred() {
  let resolve, reject
  const promise = new Promise((res, rej) => { resolve = res; reject = rej })
  return { promise, resolve, reject }
}

// Each GET of the list takes the next answer; the last one repeats. An answer
// may be a function (to hold or fail that read).
let lists
beforeEach(() => {
  setActivePinia(createPinia())
  useAuthStore().user = { email: VIEWER, role: 'creator' }
  axios.get.mockClear()
  axios.post.mockClear()
  document.body.innerHTML = ''
  lists = [[]]
  server.get = vi.fn(async (url) => {
    if (/\/schedules$/.test(url)) {
      const next = lists.length > 1 ? lists.shift() : lists[0]
      return typeof next === 'function' ? next(url) : { data: next }
    }
    return { data: [] }
  })
  server.post = vi.fn(async () => ({ data: { email_results: true, message: 'The latest result is on its way to your email address.' } }))
})

const mountPanel = (props = {}) => mount(SchedulesPanel, {
  props: { agentName: 'fin', ownerTier: true, ...props },
  global: { stubs: { 'router-link': true, ModelSelector: true, SkeletonLoader: true, ScheduleAnalyticsCard: true } },
  attachTo: document.body,
})
const rowOf = (w, id) => w.find(`[data-schedule-id="${id}"]`)
const startOf = (w, id) => rowOf(w, id).find('[data-testid="schedule-email-start"]')
const listReads = () => axios.get.mock.calls.filter(([u]) => /\/schedules$/.test(u)).length
const startPosts = () => axios.post.mock.calls.filter(([u, b]) => /\/email-me$/.test(u) && b?.enabled === true)

describe('switching result mail on from a schedule row', () => {
  it('names the recipient, posts { enabled: true } and the row reads again', async () => {
    lists = [[schedule('a')], [schedule('a', ON)]]
    const w = mountPanel()
    await flush()
    const start = startOf(w, 'a')
    expect(start.exists()).toBe(true)
    expect(start.text()).toBe('Email each result to me')
    // Who gets it, before it is pressed: the viewer's own address, in words
    // that do not read as if a mail already went.
    expect(rowOf(w, 'a').find('[data-testid="schedule-email-start-note"]').text()).toBe(
      `Will be sent to ${VIEWER}. Its latest result goes now, or a confirmation if it has not finished a run yet.`,
    )
    const readsBefore = listReads()
    await start.trigger('click')
    await flush()
    expect(axios.post).toHaveBeenCalledWith('/api/agents/fin/schedules/a/email-me', { enabled: true }, expect.anything())
    expect(listReads()).toBe(readsBefore + 1)
    const row = rowOf(w, 'a')
    expect(row.find('[data-testid="schedule-email-results"]').text()).toContain("Each run's result is emailed to you")
    expect(row.find('[data-testid="schedule-email-stop"]').exists()).toBe(true)
    expect(startOf(w, 'a').exists()).toBe(false)
    w.unmount()
  })

  it('names no address it does not have, and still says nothing has gone yet', async () => {
    useAuthStore().user = { role: 'creator' }
    lists = [[schedule('a')]]
    const w = mountPanel()
    await flush()
    expect(rowOf(w, 'a').find('[data-testid="schedule-email-start-note"]').text()).toBe(
      'Will be sent to your own email address. Its latest result goes now, or a confirmation if it has not finished a run yet.',
    )
    w.unmount()
  })

  it('says it is on only once the read says so, never by assuming', async () => {
    const held = deferred()
    lists = [[schedule('a')], () => held.promise]
    const w = mountPanel()
    await flush()
    await startOf(w, 'a').trigger('click')
    await flush()
    expect(startPosts()).toHaveLength(1)
    // The POST answered 200; the read is still out.
    expect(rowOf(w, 'a').text()).not.toContain('emailed to you')
    held.resolve({ data: [schedule('a')] })
    await flush()
    expect(rowOf(w, 'a').text()).not.toContain('emailed to you')
    expect(startOf(w, 'a').exists()).toBe(true)
    w.unmount()
  })

  it('shows nothing on a schedule the server says cannot be emailed here', async () => {
    lists = [[schedule('a', { can_email_results: false })]]
    const w = mountPanel()
    await flush()
    expect(startOf(w, 'a').exists()).toBe(false)
    expect(rowOf(w, 'a').find('[data-testid="schedule-email-results"]').exists()).toBe(false)
    w.unmount()
  })

  it('a schedule emailed to someone else keeps Stop and offers no start', async () => {
    lists = [[schedule('a', { email_results: true, email_results_to_me: false })]]
    const w = mountPanel()
    await flush()
    expect(rowOf(w, 'a').find('[data-testid="schedule-email-stop"]').exists()).toBe(true)
    expect(startOf(w, 'a').exists()).toBe(false)
    w.unmount()
  })

  it('a schedule whose mail stopped by itself says why and offers to start again', async () => {
    const why = 'Result emails stopped: the person who turned them on no longer manages this agent.'
    lists = [[schedule('a', { email_results_error: why })]]
    const w = mountPanel()
    await flush()
    expect(rowOf(w, 'a').find('[data-testid="schedule-email-error"]').text()).toBe(`Last result not emailed: ${why}`)
    expect(startOf(w, 'a').exists()).toBe(true)
    w.unmount()
  })

  it('a refusal shows its own sentence and changes nothing on the row', async () => {
    lists = [[schedule('a')]]
    const sentence = "Nothing was set up: This instance's email provider did not send the result. Check the email settings, then run the schedule again."
    server.post = vi.fn(async () => {
      const err = new Error('Request failed with status code 422')
      err.response = { status: 422, data: { detail: { code: 'email_not_sent', message: sentence } } }
      throw err
    })
    const w = mountPanel()
    await flush()
    await startOf(w, 'a').trigger('click')
    await flush()
    expect(w.text()).toContain(`Couldn't start emailing the results of "Daily digest a". ${sentence}`)
    expect(rowOf(w, 'a').text()).not.toContain('emailed to you')
    expect(rowOf(w, 'a').find('[data-testid="schedule-email-receipt"]').exists()).toBe(false)
    const start = startOf(w, 'a')
    expect(start.exists()).toBe(true)
    expect(start.attributes('disabled')).toBeUndefined()
    w.unmount()
  })

  it('while it is sending the control is busy and a second press posts nothing', async () => {
    lists = [[schedule('a')]]
    const sending = deferred()
    server.post = vi.fn(() => sending.promise)
    const w = mountPanel()
    await flush()
    await startOf(w, 'a').trigger('click')
    await flush()
    const busy = startOf(w, 'a')
    expect(busy.attributes('disabled')).toBeDefined()
    expect(busy.text()).toBe('Sending…')
    await busy.trigger('click')
    busy.element.click()
    await flush()
    expect(startPosts()).toHaveLength(1)
    sending.resolve({ data: { message: 'ok' } })
    await flush()
    w.unmount()
  })

  it('after "Stop emailing" the row offers to switch it back on', async () => {
    lists = [[schedule('a', ON)], [schedule('a')]]
    const w = mountPanel()
    await flush()
    expect(startOf(w, 'a').exists()).toBe(false)
    await rowOf(w, 'a').find('[data-testid="schedule-email-stop"]').trigger('click')
    await flush()
    expect(axios.post).toHaveBeenCalledWith('/api/agents/fin/schedules/a/email-me', { enabled: false }, expect.anything())
    expect(startOf(w, 'a').exists()).toBe(true)
    w.unmount()
  })

  it("shows the server's own sentence after it is switched on", async () => {
    lists = [[schedule('a')], [schedule('a', ON)]]
    const sentence = 'This schedule has not finished a run yet, so a confirmation went to your email address instead.'
    server.post = vi.fn(async () => ({ data: { email_results: true, message: sentence } }))
    const w = mountPanel()
    await flush()
    await startOf(w, 'a').trigger('click')
    await flush()
    const receipt = rowOf(w, 'a').find('[data-testid="schedule-email-receipt"]')
    expect(receipt.text()).toBe(sentence)
    expect(receipt.attributes('role')).toBe('status')
    w.unmount()
  })

  it('"Stop emailing" clears the sentence the switch showed', async () => {
    lists = [[schedule('a')], [schedule('a', ON)], [schedule('a')]]
    const w = mountPanel()
    await flush()
    await startOf(w, 'a').trigger('click')
    await flush()
    expect(rowOf(w, 'a').find('[data-testid="schedule-email-receipt"]').exists()).toBe(true)
    await rowOf(w, 'a').find('[data-testid="schedule-email-stop"]').trigger('click')
    await flush()
    expect(axios.post).toHaveBeenLastCalledWith('/api/agents/fin/schedules/a/email-me', { enabled: false }, expect.anything())
    expect(rowOf(w, 'a').find('[data-testid="schedule-email-receipt"]').exists()).toBe(false)
    expect(startOf(w, 'a').exists()).toBe(true)
    w.unmount()
  })

  it('a read that fails after the switch keeps the last read and says the list is stale', async () => {
    lists = [[schedule('a')], async () => { throw new Error('Network Error') }]
    const w = mountPanel()
    await flush()
    await startOf(w, 'a').trigger('click')
    await flush()
    expect(startPosts()).toHaveLength(1)
    expect(w.text()).toContain("Couldn't refresh schedules")
    expect(rowOf(w, 'a').text()).not.toContain('emailed to you')
    expect(startOf(w, 'a').exists()).toBe(true)
    w.unmount()
  })

  it('a switch still sending when the agent changes leaves nothing on the next agent', async () => {
    const sending = deferred()
    server.post = vi.fn(() => sending.promise)
    lists = [[schedule('a')], [schedule('a', { agent_name: 'ops', name: 'Ops digest a' })]]
    const w = mountPanel()
    await flush()
    await startOf(w, 'a').trigger('click')
    await flush()
    await w.setProps({ agentName: 'ops' })
    await flush()
    sending.resolve({ data: { email_results: true, message: 'The latest result is on its way to your email address.' } })
    await flush()
    const row = rowOf(w, 'a')
    expect(row.text()).toContain('Ops digest a')
    expect(row.find('[data-testid="schedule-email-receipt"]').exists()).toBe(false)
    const start = startOf(w, 'a')
    expect(start.exists()).toBe(true)
    expect(start.attributes('disabled')).toBeUndefined()
    expect(start.text()).toBe('Email each result to me')
    w.unmount()
  })
})

/**
 * #5431 — the sentence a start shows is a one-time confirmation, not a state
 * of the row. It goes at the first of: 30 seconds on screen, or a list read
 * that shows a result mail that did not go. Stop, a new start and another
 * agent clear it as before (above).
 */
describe('the sentence a start shows does not outlive what it says', () => {
  // Only the timers the panel uses: the test's own flush runs on setImmediate.
  beforeEach(() => { vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] }) })
  afterEach(() => { vi.useRealTimers() })

  const WHY = "This instance's email provider did not send the result."
  const FAILED = { ...ON, email_results_error: WHY, email_results_error_at: '2026-11-02T09:05:00Z' }
  const receiptOf = (w, id) => rowOf(w, id).find('[data-testid="schedule-email-receipt"]')
  async function pass(ms) {
    vi.advanceTimersByTime(ms)
    await flush()
  }
  async function press(w, id, testid) {
    await rowOf(w, id).find(`[data-testid="${testid}"]`).trigger('click')
    await flush()
  }
  // Any verb on a row reads the list again; the panel does not poll it.
  const readAgain = (w, id) => press(w, id, 'schedule-toggle')

  it('goes after 30 seconds on a panel nobody touches, and the row still says it is on', async () => {
    lists = [[schedule('a')], [schedule('a', ON)]]
    const w = mountPanel()
    await flush()
    await press(w, 'a', 'schedule-email-start')
    const reads = listReads()
    await pass(29_000)
    expect(receiptOf(w, 'a').text()).toBe('The latest result is on its way to your email address.')
    await pass(1_000)
    expect(receiptOf(w, 'a').exists()).toBe(false)
    expect(listReads()).toBe(reads)
    expect(rowOf(w, 'a').find('[data-testid="schedule-email-results"]').text()).toContain("Each run's result is emailed to you")
    w.unmount()
  })

  it('goes when a later read says a result was not emailed, on that row only', async () => {
    lists = [
      [schedule('a'), schedule('b')],
      [schedule('a', ON), schedule('b')],
      [schedule('a', ON), schedule('b', ON)],
      [schedule('a', FAILED), schedule('b', ON)],
    ]
    const w = mountPanel()
    await flush()
    await press(w, 'a', 'schedule-email-start')
    await press(w, 'b', 'schedule-email-start')
    // A read with nothing wrong in it leaves both where they are.
    expect(receiptOf(w, 'a').exists()).toBe(true)
    expect(receiptOf(w, 'b').exists()).toBe(true)
    await readAgain(w, 'b')
    expect(rowOf(w, 'a').find('[data-testid="schedule-email-error"]').text()).toBe(`Last result not emailed: ${WHY}`)
    expect(receiptOf(w, 'a').exists()).toBe(false)
    expect(receiptOf(w, 'b').exists()).toBe(true)
    w.unmount()
  })

  it('a second start gets its own 30 seconds, not what the first one left', async () => {
    lists = [[schedule('a')], [schedule('a', ON)], [schedule('a')], [schedule('a', ON)]]
    const w = mountPanel()
    await flush()
    await press(w, 'a', 'schedule-email-start')
    await pass(20_000)
    await press(w, 'a', 'schedule-email-stop')
    expect(receiptOf(w, 'a').exists()).toBe(false)
    await press(w, 'a', 'schedule-email-start')
    await pass(20_000)
    expect(receiptOf(w, 'a').exists()).toBe(true)
    await pass(10_000)
    expect(receiptOf(w, 'a').exists()).toBe(false)
    w.unmount()
  })

  it('an old note does not swallow the sentence when the read after the start fails', async () => {
    const old = 'Result emails stopped: the person who turned them on no longer manages this agent.'
    lists = [
      [schedule('a', { email_results_error: old, email_results_error_at: '2026-11-01T09:05:00Z' })],
      async () => { throw new Error('Network Error') },
    ]
    const w = mountPanel()
    await flush()
    await press(w, 'a', 'schedule-email-start')
    expect(w.text()).toContain("Couldn't refresh schedules")
    expect(receiptOf(w, 'a').exists()).toBe(true)
    await pass(30_000)
    expect(receiptOf(w, 'a').exists()).toBe(false)
    w.unmount()
  })

  it.each([
    ['the agent changes', (w) => w.setProps({ agentName: 'ops' })],
    ['the panel closes', (w) => w.unmount()],
  ])('no wait is left running when %s', async (_when, leave) => {
    lists = [[schedule('a')], [schedule('a', ON)], [schedule('a', { agent_name: 'ops' })]]
    const w = mountPanel()
    await flush()
    const before = vi.getTimerCount()
    await press(w, 'a', 'schedule-email-start')
    expect(vi.getTimerCount()).toBe(before + 1)
    await leave(w)
    await flush()
    expect(vi.getTimerCount()).toBe(before)
  })
})
