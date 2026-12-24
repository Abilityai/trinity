// @vitest-environment jsdom
/**
 * The Run now review after the server says the schedule changed since it was
 * opened. The review then shows the current version, which the person has not
 * read yet. Running it takes a fresh act on that version:
 *
 * - focus leaves the run button (it goes to Cancel, the safe action);
 * - the run button is disabled from the refusal until the person says they
 *   reviewed the version now shown, so neither a repeated key press nor a
 *   repeated click starts it;
 * - after that, the run sends the version now shown.
 *
 * MOUNTED against the real SchedulesPanel and ScheduleRunNowDialog.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises, DOMWrapper } from '@vue/test-utils'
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

import SchedulesPanel from '../../src/components/SchedulesPanel.vue'

const FIRST = '2026-11-01T08:00:00.123456Z'
const CURRENT = '2026-11-05T08:00:00Z'

const schedule = (id, over = {}) => ({
  id, agent_name: 'fin', name: `sched ${id}`, cron_expression: '0 9 * * *',
  message: 'Reviewed prompt.', enabled: true, timezone: 'UTC', description: null,
  created_at: '2026-10-01T00:00:00Z', updated_at: FIRST,
  last_run_at: null, next_run_at: null, timeout_seconds: 3600,
  allowed_tools: ['Read'], model: 'claude-sentinel-model',
  validation_enabled: false, validation_prompt: null,
  deliver_to_workspace_email: null, can_manage_webhook: true,
  runs_as: 'shared_person', runs_as_reason: { code: 'creator_not_owner_tier', message: 'r' },
  created_by_you: false, created_by: 'Priya Q.', can_take_over: true, run_now_lifts: true,
  ...over,
})

async function flush () {
  for (let i = 0; i < 6; i++) { await nextTick(); await flushPromises() }
}

const page = () => new DOMWrapper(document.body)
const confirmButton = () => page().find('[data-testid="run-now-review-confirm"]')
const testidOfFocus = () => document.activeElement?.getAttribute('data-testid')
const conflict = (code) => Object.assign(new Error('409'), {
  response: { status: 409, data: { detail: { code, message: `server ${code}` } } },
})

let lists
let trigger
let releaseReload
beforeEach(() => {
  setActivePinia(createPinia())
  document.body.innerHTML = ''
  releaseReload = null
  lists = [[schedule('a')], [schedule('a', { message: 'A newer prompt', updated_at: CURRENT })]]
  trigger = vi.fn()
    .mockRejectedValueOnce(conflict('schedule_changed_since_review'))
    .mockResolvedValue({ data: {} })
  server.get = vi.fn(async (url) => {
    if (/\/schedules$/.test(url)) return { data: lists.length > 1 ? lists.shift() : lists[0] }
    return { data: [] }
  })
  server.post = vi.fn(async (url, body) => (/\/trigger$/.test(url) ? trigger(url, body) : { data: {} }))
})

const sentVersions = () => trigger.mock.calls.map(([, body]) => body.expected_updated_at)

async function openAndRunOnce () {
  const w = mount(SchedulesPanel, {
    props: { agentName: 'fin', ownerTier: true },
    global: { stubs: { 'router-link': true, ModelSelector: true, SkeletonLoader: true, ScheduleAnalyticsCard: true } },
    attachTo: document.body,
  })
  await flush()
  await w.find('[data-schedule-id="a"]').find('button[title^="Run now"]').trigger('click')
  await flush()
  confirmButton().element.focus() // a real click focuses the button it lands on
  await confirmButton().trigger('click')
  return w
}

describe('after a "changed since review" refusal', () => {
  it('the run button does not keep focus while the review now shows another version', async () => {
    const w = await openAndRunOnce()
    await flush()
    expect(page().find('[data-testid="run-now-review-prompt"]').text()).toBe('A newer prompt')
    expect(testidOfFocus()).not.toBe('run-now-review-confirm')
    expect(testidOfFocus()).toBe('run-now-review-cancel')
    w.unmount()
  })

  it('a repeated click on the run button starts nothing until the person says they reviewed it', async () => {
    const w = await openAndRunOnce()
    await flush()
    expect(confirmButton().attributes('disabled')).toBeDefined()
    await confirmButton().trigger('click')
    await flush()
    expect(sentVersions()).toEqual([FIRST])

    const notice = page().find('[data-testid="run-now-review-error"]')
    expect(notice.text()).toMatch(/changed after you opened this review/)
    const reviewed = notice.findAll('button').find((b) => /reviewed this version/i.test(b.text()))
    await reviewed.trigger('click')
    await flush()
    expect(page().find('[data-testid="run-now-review-error"]').exists()).toBe(false)
    expect(testidOfFocus()).toBe('run-now-review-cancel')
    expect(confirmButton().attributes('disabled')).toBeUndefined()
    await confirmButton().trigger('click')
    await flush()
    expect(sentVersions()).toEqual([FIRST, CURRENT])
    w.unmount()
  })

  it('closing the notice counts as having read it', async () => {
    const w = await openAndRunOnce()
    await flush()
    await page().find('[data-testid="run-now-review-error"]').find('button[aria-label^="Dismiss error"]').trigger('click')
    await flush()
    await confirmButton().trigger('click')
    await flush()
    expect(sentVersions()).toEqual([FIRST, CURRENT])
    w.unmount()
  })

  it('a click while the current version is still loading starts nothing', async () => {
    server.get = vi.fn(async (url) => {
      if (!/\/schedules$/.test(url)) return { data: [] }
      if (lists.length > 1) return { data: lists.shift() }
      await new Promise((resolve) => { releaseReload = resolve })
      return { data: lists[0] }
    })
    const w = await openAndRunOnce()
    await flush()
    expect(releaseReload).toBeTypeOf('function')
    // The reviewed copy is still shown, the run button cannot be used, and
    // nothing yet says the current version is on screen.
    expect(page().find('[data-testid="run-now-review-prompt"]').text()).toBe('Reviewed prompt.')
    expect(confirmButton().attributes('disabled')).toBeDefined()
    expect(page().find('[data-testid="run-now-review-error"]').exists()).toBe(false)
    await confirmButton().trigger('click')
    await flush()
    expect(sentVersions()).toEqual([FIRST])
    releaseReload()
    await flush()
    expect(page().find('[data-testid="run-now-review-prompt"]').text()).toBe('A newer prompt')
    expect(page().find('[data-testid="run-now-review-error"]').text()).toMatch(/current version is shown now/)
    expect(confirmButton().attributes('disabled')).toBeDefined()
    w.unmount()
  })

  it('opening the review again starts it fresh', async () => {
    const w = await openAndRunOnce()
    await flush()
    await page().find('[data-testid="run-now-review-cancel"]').trigger('click')
    await flush()
    await w.find('[data-schedule-id="a"]').find('button[title^="Run now"]').trigger('click')
    await flush()
    expect(page().find('[data-testid="run-now-review-error"]').exists()).toBe(false)
    expect(confirmButton().attributes('disabled')).toBeUndefined()
    w.unmount()
  })
})

it('when the person says they reviewed the version, focus moves to Cancel, not to the page', async () => {
  const w = await openAndRunOnce()
  await flush()
  const reviewed = page().find('[data-testid="run-now-review-error"]').findAll('button')
    .find((b) => /reviewed this version/i.test(b.text()))
  reviewed.element.focus() // a real click focuses the button it lands on
  await reviewed.trigger('click')
  await flush()
  expect(page().find('[data-testid="run-now-review-error"]').exists()).toBe(false)
  expect(testidOfFocus()).toBe('run-now-review-cancel')
  w.unmount()
})

/**
 * The refusal's reload answers the review that asked for it, and no other.
 * The server here holds each schedule's current version and refuses a run
 * that names another one, as the scheduler does.
 */
describe('a review opened while an earlier refusal is still loading the current version', () => {
  let store
  let hold
  const deferred = () => { let release; const p = new Promise((r) => { release = r }); return { p, release } }
  const sent = () => trigger.mock.calls.map(([url, body]) => [url.split('/schedules/')[1].split('/')[0], body.expected_updated_at])
  const title = () => page().find('#run-now-review-title').text()
  const prompt = () => page().find('[data-testid="run-now-review-prompt"]').text()
  const runButtonFor = (w, id) => w.find(`[data-schedule-id="${id}"]`).find('button[title^="Run now"]')

  beforeEach(() => {
    store = {
      a: schedule('a'),
      b: schedule('b', { message: 'The prompt of b.', updated_at: '2026-11-02T08:00:00Z' }),
    }
    hold = null
    server.get = vi.fn(async (url) => {
      if (!/\/schedules$/.test(url)) return { data: [] }
      const h = hold
      hold = null
      if (h) await h.p
      return { data: Object.values(store).map((s) => ({ ...s })) }
    })
    trigger = vi.fn(async (url, body) => {
      const id = url.split('/schedules/')[1].split('/')[0]
      if (body.expected_updated_at && body.expected_updated_at !== store[id].updated_at) {
        throw conflict('schedule_changed_since_review')
      }
      return { data: {} }
    })
  })

  // Open a's review, then a's creator edits it, then the person presses run:
  // the server refuses, and the reload of the list is held until `release`.
  async function refusedWithReloadHeld () {
    const w = mount(SchedulesPanel, {
      props: { agentName: 'fin', ownerTier: true },
      global: { stubs: { 'router-link': true, ModelSelector: true, SkeletonLoader: true, ScheduleAnalyticsCard: true } },
      attachTo: document.body,
    })
    await flush()
    await runButtonFor(w, 'a').trigger('click')
    await flush()
    store.a = schedule('a', { message: 'A newer prompt', updated_at: CURRENT })
    const reload = deferred()
    hold = reload
    await confirmButton().trigger('click')
    await flush()
    expect(server.get.mock.calls.filter(([u]) => /\/schedules$/.test(u))).toHaveLength(2)
    return { w, release: async () => { reload.release(); await flush() } }
  }

  it('the same schedule opened again keeps the version it was opened on', async () => {
    const { w, release } = await refusedWithReloadHeld()
    await page().find('[data-testid="run-now-review-cancel"]').trigger('click')
    await flush()
    await runButtonFor(w, 'a').trigger('click')
    await flush()
    const opened = prompt()
    await release()

    expect(title()).toBe('Run “sched a” now?')
    expect(prompt()).toBe(opened)
    expect(page().find('[data-testid="run-now-review-error"]').exists()).toBe(false)

    // Running sends the version on screen; the server refuses it, and the
    // current version then waits for the person's acknowledgement.
    await confirmButton().trigger('click')
    await flush()
    expect(prompt()).toBe('A newer prompt')
    expect(confirmButton().attributes('disabled')).toBeDefined()
    await confirmButton().trigger('click')
    await flush()
    expect(sent()).toEqual([['a', FIRST], ['a', FIRST]])
    w.unmount()
  })

  it('another schedule opened meanwhile stays that schedule', async () => {
    const { w, release } = await refusedWithReloadHeld()
    await page().find('[data-testid="run-now-review-cancel"]').trigger('click')
    await flush()
    await runButtonFor(w, 'b').trigger('click')
    await flush()
    await release()

    expect(title()).toBe('Run “sched b” now?')
    expect(prompt()).toBe('The prompt of b.')
    expect(page().find('[data-testid="run-now-review-error"]').exists()).toBe(false)
    expect(confirmButton().attributes('disabled')).toBeUndefined()
    await confirmButton().trigger('click')
    await flush()
    expect(sent()).toEqual([['a', FIRST], ['b', '2026-11-02T08:00:00Z']])
    expect(page().find('[data-testid="run-now-review"]').exists()).toBe(false)
    w.unmount()
  })

  it('a review closed before the reload lands is opened again fresh', async () => {
    const { w, release } = await refusedWithReloadHeld()
    await page().find('[data-testid="run-now-review-cancel"]').trigger('click')
    await flush()
    await release()
    expect(page().find('[data-testid="run-now-review"]').exists()).toBe(false)

    await runButtonFor(w, 'a').trigger('click')
    await flush()
    expect(prompt()).toBe('A newer prompt')
    expect(page().find('[data-testid="run-now-review-error"]').exists()).toBe(false)
    await confirmButton().trigger('click')
    await flush()
    expect(sent()).toEqual([['a', FIRST], ['a', CURRENT]])
    w.unmount()
  })
})
