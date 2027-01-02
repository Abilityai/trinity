// @vitest-environment jsdom
/**
 * trinity-enterprise#1627 — the agent's owner stops a schedule someone else
 * created, without taking it over. MOUNTED against the real panel.
 *
 * - Disabling or deleting a schedule another person created asks first, and
 *   the dialog names its creator (the server's `created_by`; "another person"
 *   when the read names nobody). Enabling never asks; the owner's own
 *   schedules keep today's behaviour.
 * - A share holder switches their own schedule through the update route: the
 *   enable/disable routes are the owner's, and answered "Agent not found".
 * - The Edit form sends `enabled` only when the person changed it, so saving
 *   a form opened before the owner disabled the schedule cannot switch it on.
 * - The webhook panel says when the webhook is off because the schedule is.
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
const puts = () => axios.put.mock.calls

describe("the owner disables a schedule another person created", () => {
  it('asks first, names the creator, and switches it only on confirm', async () => {
    lists = [[schedule('a')]]
    const w = mountPanel()
    await flush()
    await rowOf(w, 'a').find('[data-testid="schedule-toggle"]').trigger('click')
    await flush()
    expect(dialogTitle()).toBe('Disable this schedule?')
    expect(dialogMessage()).toBe('“sched a” was created by Priya Quinn. It stops running, and so does its webhook. They will be told, and they can enable it again. To stop it for good, delete it.')
    expect(page().find('[data-testid="confirm-dialog-confirm"]').text()).toBe('Disable')
    expect(posts(/\/disable$/)).toHaveLength(0)
    await confirm()
    await flush()
    expect(posts(/\/schedules\/a\/disable$/)).toHaveLength(1)
    expect(puts()).toHaveLength(0)
    w.unmount()
  })

  it('a read that names no creator says "another person"', async () => {
    lists = [[schedule('a', { created_by: null })]]
    const w = mountPanel()
    await flush()
    await rowOf(w, 'a').find('[data-testid="schedule-toggle"]').trigger('click')
    await flush()
    expect(dialogMessage()).toMatch(/^“sched a” was created by another person\. /)
    w.unmount()
  })

  it('enabling it again never asks', async () => {
    lists = [[schedule('a', { enabled: false })]]
    const w = mountPanel()
    await flush()
    await rowOf(w, 'a').find('[data-testid="schedule-toggle"]').trigger('click')
    await flush()
    expect(dialogShown()).toBe(false)
    expect(posts(/\/schedules\/a\/enable$/)).toHaveLength(1)
    w.unmount()
  })

  it("the owner's own schedule switches at once, as before", async () => {
    lists = [[schedule('a', { created_by_you: true, created_by: null })]]
    const w = mountPanel()
    await flush()
    await rowOf(w, 'a').find('[data-testid="schedule-toggle"]').trigger('click')
    await flush()
    expect(dialogShown()).toBe(false)
    expect(posts(/\/schedules\/a\/disable$/)).toHaveLength(1)
    w.unmount()
  })
})

describe("the owner deletes a schedule another person created", () => {
  it('the dialog names the creator and says they will be told', async () => {
    lists = [[schedule('a')]]
    const w = mountPanel()
    await flush()
    await rowOf(w, 'a').find('[title="Delete"]').trigger('click')
    await flush()
    expect(dialogTitle()).toBe('Delete this schedule?')
    expect(dialogMessage()).toBe('“sched a” was created by Priya Quinn. It stops running and leaves this list, and they will be told. A run already in progress will finish.')
    expect(axios.delete).not.toHaveBeenCalled()
    await confirm()
    await flush()
    expect(axios.delete.mock.calls.map(([u]) => u)).toEqual(['/api/agents/fin/schedules/a'])
    w.unmount()
  })

  it("the owner's own schedule keeps today's dialog", async () => {
    lists = [[schedule('a', { created_by_you: true, created_by: null })]]
    const w = mountPanel()
    await flush()
    await rowOf(w, 'a').find('[title="Delete"]').trigger('click')
    await flush()
    expect(dialogTitle()).toBe('Delete Schedule')
    expect(dialogMessage()).toBe('Are you sure you want to delete the schedule "sched a"?')
    w.unmount()
  })
})

describe('a share holder switches their own schedule', () => {
  it('through the update route, never the owner-only enable/disable routes', async () => {
    lists = [[schedule('a', { created_by_you: true, created_by: null, can_take_over: false })]]
    const w = mountPanel({ ownerTier: false })
    await flush()
    await rowOf(w, 'a').find('[data-testid="schedule-toggle"]').trigger('click')
    await flush()
    expect(dialogShown()).toBe(false)
    expect(posts(/\/(enable|disable)$/)).toHaveLength(0)
    expect(puts()).toEqual([['/api/agents/fin/schedules/a', { enabled: false }, expect.anything()]])
    w.unmount()
  })

  it('and switches it back on the same way', async () => {
    lists = [[schedule('a', { enabled: false, created_by_you: true, created_by: null, can_take_over: false })]]
    const w = mountPanel({ ownerTier: false })
    await flush()
    await rowOf(w, 'a').find('[data-testid="schedule-toggle"]').trigger('click')
    await flush()
    expect(puts()).toEqual([['/api/agents/fin/schedules/a', { enabled: true }, expect.anything()]])
    w.unmount()
  })
})

describe('the Edit form sends `enabled` only when it changed', () => {
  const openEditAndSave = async (w, { flip = false } = {}) => {
    await rowOf(w, 'a').find('[title="Edit"]').trigger('click')
    await flush()
    if (flip) await w.find('input#enabled').setValue(!w.find('input#enabled').element.checked)
    await w.find('form').trigger('submit')
    await flush()
    return puts()[0][1]
  }

  it('a save that did not touch it leaves it out', async () => {
    lists = [[schedule('a', { enabled: false, created_by_you: true, created_by: null })]]
    const w = mountPanel({ ownerTier: false })
    await flush()
    const body = await openEditAndSave(w)
    expect('enabled' in body).toBe(false)
    expect(body.message).toBe('Prompt of a')
    w.unmount()
  })

  it('a save that changed it sends it', async () => {
    lists = [[schedule('a', { enabled: false, created_by_you: true, created_by: null })]]
    const w = mountPanel({ ownerTier: false })
    await flush()
    const body = await openEditAndSave(w, { flip: true })
    expect(body.enabled).toBe(true)
    w.unmount()
  })
})

describe('the webhook panel of a disabled schedule', () => {
  const openWebhook = async (w) => {
    const opener = rowOf(w, 'a').findAll('button').find((b) => /Webhook/.test(b.text()))
    await opener.trigger('click')
    await flush()
  }

  it('says the webhook is off while the schedule is, and keeps the URL', async () => {
    lists = [[schedule('a', { enabled: false })]]
    webhook = { ...webhook, webhook_enabled: false }
    const w = mountPanel()
    await flush()
    await openWebhook(w)
    expect(w.find('[data-testid="schedule-webhook-paused"]').text()).toBe('Off while the schedule is disabled. It comes back on when the schedule is enabled.')
    expect(w.text()).toContain('Webhook URL')
    w.unmount()
  })

  it('says nothing when the webhook is on', async () => {
    lists = [[schedule('a', { webhook_enabled: true })]]
    const w = mountPanel()
    await flush()
    await openWebhook(w)
    expect(w.text()).toContain('Webhook URL')
    expect(w.find('[data-testid="schedule-webhook-paused"]').exists()).toBe(false)
    w.unmount()
  })
})
