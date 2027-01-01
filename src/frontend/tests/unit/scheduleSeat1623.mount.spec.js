// @vitest-environment jsdom
/**
 * trinity-enterprise#1623 — a seated person's schedule, and a schedule whose
 * creator no longer has access. MOUNTED against the real panel.
 *
 * - A schedule the server reads `runs_as: 'seat'` shows a quiet note naming
 *   whose seat its runs use, and never the "Runs without shell" warning.
 * - Disabling or deleting a schedule whose creator no longer has access
 *   (`created_by_has_access: false`) says so, and never promises a notice:
 *   nobody outside the agent is told.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises, DOMWrapper } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { nextTick } from 'vue'

const server = vi.hoisted(() => ({ get: null }))
vi.mock('axios', () => {
  const instance = {
    get: vi.fn((...a) => server.get(...a)),
    post: vi.fn(async () => ({ data: {} })),
    delete: vi.fn(async () => ({ data: {} })),
    put: vi.fn(async () => ({ data: {} })),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
  }
  return { default: { ...instance, create: vi.fn(() => instance) } }
})

import axios from 'axios'
import SchedulesPanel from '../../src/components/SchedulesPanel.vue'

const schedule = (id, over = {}) => ({
  id, agent_name: 'fin', name: `sched ${id}`, cron_expression: '0 9 * * *',
  message: `Prompt of ${id}`, enabled: true, timezone: 'UTC', description: null,
  created_at: '2026-10-01T00:00:00Z', updated_at: '2026-11-01T08:00:00Z',
  last_run_at: null, next_run_at: null, timeout_seconds: 3600,
  allowed_tools: null, model: null, validation_enabled: false, validation_prompt: null,
  deliver_to_workspace_email: null, can_manage_webhook: true, webhook_enabled: false,
  runs_as: 'shared_person', runs_as_reason: { code: 'creator_not_owner_tier', message: 'r' },
  created_by_you: false, created_by: 'Priya Quinn', can_take_over: true,
  ...over,
})

let lists
let webhook
beforeEach(() => {
  setActivePinia(createPinia())
  for (const m of [axios.get, axios.post, axios.put, axios.delete]) m.mockClear()
  document.body.innerHTML = ''
  lists = [[]]
  webhook = { schedule_id: 'a', has_token: true, webhook_enabled: true, webhook_url: 'https://example.com/api/webhooks/tok', auth_enabled: false, has_secret: false }
  server.get = vi.fn(async (url) => {
    if (/\/schedules$/.test(url)) return { data: lists.length > 1 ? lists.shift() : lists[0] }
    if (/\/webhook$/.test(url)) return { data: webhook }
    return { data: {} }
  })
})

async function flush() {
  for (let i = 0; i < 6; i++) { await nextTick(); await flushPromises() }
}

const mountPanel = (props = {}) => mount(SchedulesPanel, {
  props: { agentName: 'fin', ownerTier: true, ...props },
  global: { stubs: { 'router-link': true, ModelSelector: true, SkeletonLoader: true, ScheduleAnalyticsCard: true } },
  attachTo: document.body,
})

const page = () => new DOMWrapper(document.body)
const rowOf = (w, id) => w.find(`[data-schedule-id="${id}"]`)
const dialogShown = () => page().find('[data-testid="confirm-dialog-title"]').exists()
const dialogTitle = () => page().find('[data-testid="confirm-dialog-title"]').text()
const dialogMessage = () => page().find('[data-testid="confirm-dialog-message"]').text()
const confirm = () => page().find('[data-testid="confirm-dialog-confirm"]').trigger('click')
const posts = (re) => axios.post.mock.calls.filter(([u]) => re.test(u))

describe("a seated person's schedule", () => {
  it('names whose seat its runs use, with no warning badge', async () => {
    lists = [[schedule('a', {
      runs_as: 'seat', runs_as_reason: { code: 'creator_seated', message: 'm' }, can_take_over: false,
    })]]
    const w = mountPanel()
    await flush()
    const row = rowOf(w, 'a')
    expect(row.find('[data-testid="schedule-runs-as-seat"]').text()).toBe("Runs with Priya Quinn's seat access.")
    expect(row.find('[data-testid="schedule-runs-as-badge"]').exists()).toBe(false)
    expect(row.find('[data-testid="schedule-take-over"]').exists()).toBe(false)
    w.unmount()
  })

  it('a read that names no creator shows no note', async () => {
    lists = [[schedule('a', { runs_as: 'seat', created_by: null, created_by_you: true })]]
    const w = mountPanel({ ownerTier: false })
    await flush()
    expect(rowOf(w, 'a').find('[data-testid="schedule-runs-as-seat"]').exists()).toBe(false)
    w.unmount()
  })

  it("an owner-rated schedule shows no seat note", async () => {
    lists = [[schedule('a', { runs_as: 'owner', runs_as_reason: null, can_take_over: false })]]
    const w = mountPanel()
    await flush()
    expect(rowOf(w, 'a').find('[data-testid="schedule-runs-as-seat"]').exists()).toBe(false)
    w.unmount()
  })
})

describe('a schedule whose creator no longer has access', () => {
  it('the disable dialog says it does not run and promises no notice', async () => {
    lists = [[schedule('a', { created_by_has_access: false })]]
    const w = mountPanel()
    await flush()
    await rowOf(w, 'a').find('[data-testid="schedule-toggle"]').trigger('click')
    await flush()
    expect(dialogTitle()).toBe('Disable this schedule?')
    expect(dialogMessage()).toBe('“sched a” was created by Priya Quinn, who no longer has access to this agent, so it does not run. To remove it, delete it.')
    await confirm()
    await flush()
    expect(posts(/\/schedules\/a\/disable$/)).toHaveLength(1)
    w.unmount()
  })

  it('the delete dialog says they no longer have access and promises no notice', async () => {
    lists = [[schedule('a', { created_by_has_access: false })]]
    const w = mountPanel()
    await flush()
    await rowOf(w, 'a').find('[title="Delete"]').trigger('click')
    await flush()
    expect(dialogTitle()).toBe('Delete this schedule?')
    expect(dialogMessage()).toBe('“sched a” was created by Priya Quinn, who no longer has access to this agent. It leaves this list. A run already in progress will finish.')
    w.unmount()
  })

  it("a creator who keeps access keeps today's texts", async () => {
    for (const access of [true, null, undefined]) {
      lists = [[schedule('a', { created_by_has_access: access })]]
      const w = mountPanel()
      await flush()
      await rowOf(w, 'a').find('[title="Delete"]').trigger('click')
      await flush()
      expect(dialogMessage()).toBe('“sched a” was created by Priya Quinn. It stops running and leaves this list, and they will be told. A run already in progress will finish.')
      w.unmount()
      document.body.innerHTML = ''
    }
  })
})

describe('a schedule that does not run because its creator lost access', () => {
  const lost = (over = {}) => schedule('a', {
    runs_as_reason: { code: 'creator_lost_access', message: 'The person who created it no longer has access to this agent, so it does not run.' },
    created_by_has_access: false,
    ...over,
  })

  it('says it does not run, and Run now is off with the reason', async () => {
    lists = [[lost()]]
    const w = mountPanel()
    await flush()
    const row = rowOf(w, 'a')
    expect(row.find('[data-testid="schedule-runs-as-badge"]').text()).toBe('Does not run')
    const run = row.find('[data-testid="schedule-run-now"]')
    expect(run.attributes('disabled')).toBeDefined()
    expect(run.attributes('title')).toBe('Does not run: its creator no longer has access to this agent')
    await run.trigger('click')
    await flush()
    expect(posts(/\/trigger$/)).toEqual([])
    expect(dialogShown()).toBe(false)
    w.unmount()
  })

  it('a creator who keeps access keeps the old badge and a working Run now', async () => {
    lists = [[schedule('a')]]
    const w = mountPanel()
    await flush()
    const row = rowOf(w, 'a')
    expect(row.find('[data-testid="schedule-runs-as-badge"]').text()).toBe('Runs without shell')
    expect(row.find('[data-testid="schedule-run-now"]').attributes('disabled')).toBeUndefined()
    w.unmount()
  })

  it('a refusal that beats the list to it says why, not "already running"', async () => {
    lists = [[schedule('a', { runs_as: 'owner', runs_as_reason: null, created_by: null, can_take_over: false })]]
    const message = 'Not run: the person who created this schedule no longer has access to this agent. The agent\'s owner or an admin can take it over or delete it.'
    axios.post.mockImplementationOnce(async () => {
      const err = new Error('409')
      err.response = { status: 409, data: { detail: { code: 'schedule_creator_lost_access', message } } }
      throw err
    })
    const w = mountPanel()
    await flush()
    await rowOf(w, 'a').find('[data-testid="schedule-run-now"]').trigger('click')
    await flush()
    expect(page().text()).toContain(message)
    expect(page().text()).not.toContain('is already running')
    w.unmount()
  })

  it('the same refusal inside the Run now review says only why, and the list reloads', async () => {
    // The review opens on a read older than the creator's lost access; the
    // next read of the list is the one that says the schedule does not run.
    lists = [[schedule('a', { run_now_lifts: true })], [lost({ run_now_lifts: true })]]
    const message = 'Not run: the person who created this schedule no longer has access to this agent. The agent\'s owner or an admin can take it over or delete it.'
    axios.post.mockImplementationOnce(async () => {
      const err = new Error('409')
      err.response = { status: 409, data: { detail: { code: 'schedule_creator_lost_access', message } } }
      throw err
    })
    const listReads = () => axios.get.mock.calls.filter(([u]) => /\/schedules$/.test(u)).length
    const w = mountPanel()
    await flush()
    await rowOf(w, 'a').find('[data-testid="schedule-run-now"]').trigger('click')
    await flush()
    const run = page().find('[data-testid="run-now-review-confirm"]')
    expect(run.exists()).toBe(true)
    const readsBefore = listReads()
    await run.trigger('click')
    await flush()
    expect(posts(/\/trigger$/)).toHaveLength(1)
    const notice = page().find('[data-testid="run-now-review-error"]')
    expect(notice.find('p').text()).toBe(message)
    expect(notice.text()).not.toContain('is already running')
    expect(listReads()).toBe(readsBefore + 1)
    expect(rowOf(w, 'a').find('[data-testid="schedule-runs-as-badge"]').text()).toBe('Does not run')
    w.unmount()
  })
})

describe('taking over a schedule that does not run', () => {
  it('the owner may take it over, and the dialog says it does not run', async () => {
    lists = [[schedule('a', {
      runs_as_reason: { code: 'creator_lost_access', message: 'm' }, created_by_has_access: false,
    })]]
    const w = mountPanel()
    await flush()
    await rowOf(w, 'a').find('[data-testid="schedule-take-over"]').trigger('click')
    await flush()
    const d = page().find('[data-testid="take-over-dialog"]')
    expect(d.text()).toContain('Priya Quinn created this schedule and no longer has access to this agent, so it does not run.')
    expect(d.text()).not.toMatch(/can no longer edit or delete it/)
    w.unmount()
  })

  it('seat reach off names the switch', async () => {
    lists = [[schedule('a', { runs_as_reason: { code: 'seat_reach_off', message: 'm' } })]]
    const w = mountPanel()
    await flush()
    await rowOf(w, 'a').find('[data-testid="schedule-take-over"]').trigger('click')
    await flush()
    expect(page().find('[data-testid="take-over-dialog"]').text()).toContain('Seat reach is off on this agent')
    w.unmount()
  })
})

// A schedule its creator switched off can keep its webhook on (a webhook-only
// schedule). There the switch would enable it, so the owner's way to stop the
// webhook, short of deleting the schedule or revoking its URL, is this button:
// it calls the disable route, which stops the webhook and keeps the URL.
describe('turning off the webhook of a schedule its creator switched off', () => {
  const offWithWebhook = (over = {}) => schedule('a', { enabled: false, webhook_enabled: true, ...over })
  const TURN_OFF = '[data-testid="schedule-webhook-turn-off"]'
  async function openWebhook(w) {
    const opener = rowOf(w, 'a').findAll('button').find((b) => /Webhook/.test(b.text()))
    await opener.trigger('click')
    await flush()
  }

  it('asks first, then stops the webhook through the disable route and says it is off', async () => {
    lists = [[offWithWebhook()], [offWithWebhook({ webhook_enabled: false })]]
    const w = mountPanel()
    await flush()
    await openWebhook(w)
    const button = w.find(TURN_OFF)
    expect(button.text()).toBe('Turn off')
    await button.trigger('click')
    await flush()
    expect(dialogTitle()).toBe('Turn off this webhook?')
    expect(dialogMessage()).toBe('“sched a” was created by Priya Quinn. Its webhook stops and the URL is kept. They will be told. Enabling the schedule turns the webhook back on and also starts its timed runs.')
    expect(posts(/\/disable$/)).toHaveLength(0)
    await confirm()
    await flush()
    expect(posts(/\/disable$/).map(([u]) => u)).toEqual(['/api/agents/fin/schedules/a/disable'])
    expect(w.find('[data-testid="schedule-webhook-paused"]').exists()).toBe(true)
    expect(w.find(TURN_OFF).exists()).toBe(false)
    w.unmount()
  })

  it('promises no notice to a creator who no longer has access', async () => {
    lists = [[offWithWebhook({ created_by_has_access: false })]]
    const w = mountPanel()
    await flush()
    await openWebhook(w)
    await w.find(TURN_OFF).trigger('click')
    await flush()
    expect(dialogMessage()).toBe('“sched a” was created by Priya Quinn, who no longer has access to this agent. Its webhook stops and the URL is kept.')
    w.unmount()
  })

  it.each([
    ['the schedule is on (its switch stops the webhook)', { enabled: true }, {}],
    ['the caller created it', { created_by_you: true }, {}],
    ['the webhook is already off', {}, { webhook_enabled: false }],
    ['the caller is not at the owner tier', { created_by_you: true }, {}, { ownerTier: false }],
  ])('is not offered when %s', async (_why, over, status, props = {}) => {
    lists = [[offWithWebhook(over)]]
    webhook = { ...webhook, ...status }
    const w = mountPanel(props)
    await flush()
    await openWebhook(w)
    expect(w.find(TURN_OFF).exists()).toBe(false)
    w.unmount()
  })
})
