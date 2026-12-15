// @vitest-environment jsdom
/**
 * GCHAT-WEBHOOK — the Google Chat webhooks panel (agent Sharing tab).
 *
 * MOUNTED (#2918): the store is real; `@/api` is a recorder. Proves the URL is
 * validated before it is sent and never kept after, the Test button's call and
 * confirmation, settings saves only when changed, Remove asks first with the
 * safe action focused, and the empty / failed states are distinct.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

vi.mock('@/api', () => ({ default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() } }))
vi.mock('../../src/api', () => ({ default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() } }))

import api from '../../src/api'
import Panel from '@/components/GoogleChatWebhooksPanel.vue'

const AGENT = 'ops-agent'
const BASE = `/api/agents/${AGENT}/google-chat-webhooks`
const URL = 'https://chat.googleapis.com/v1/spaces/AAAA/messages?key=FAKE&token=FAKE'
const HOOK = {
  name: 'alerts', space: 'spaces/AAAA', masked_url: 'https://chat.googleapis.com/v1/spaces/AAAA/messages?key=****&token=****',
  message_prefix: '', enabled: true, notify_min_priority: null, last_error: null, last_posted_at: null,
}

let wrapper

async function mountWith(list) {
  api.get.mockResolvedValue({ data: { webhooks: list } })
  setActivePinia(createPinia())
  wrapper = mount(Panel, { props: { agentName: AGENT }, attachTo: document.body })
  await flushPromises()
  return wrapper
}

const input = (id) => wrapper.find(`#${id}`)

describe('GoogleChatWebhooksPanel', () => {
  beforeEach(() => { vi.clearAllMocks() })
  afterEach(() => { wrapper?.unmount(); wrapper = null })

  it('empty state only after a successful empty read; failed read shows LoadFailed', async () => {
    await mountWith([])
    expect(wrapper.find('[data-testid="gchat-empty"]').exists()).toBe(true)
    wrapper.unmount()
    api.get.mockRejectedValue({ response: { status: 500, data: { detail: 'boom' } } })
    setActivePinia(createPinia())
    wrapper = mount(Panel, { props: { agentName: AGENT } })
    await flushPromises()
    expect(wrapper.find('[data-testid="gchat-empty"]').exists()).toBe(false)
    expect(wrapper.text()).toContain("Couldn't load the Google Chat webhooks")
  })

  it('refuses a non-Chat URL without calling the API', async () => {
    await mountWith([])
    await input('gchat-new-url').setValue('https://evil.example/hook')
    await wrapper.find('[data-testid="gchat-add-form"]').trigger('submit')
    expect(api.put).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain("isn't a Google Chat webhook URL")
  })

  it('adds a webhook with its prefix and clears the URL field afterwards', async () => {
    await mountWith([])
    api.put.mockResolvedValue({ data: { webhooks: [{ ...HOOK, message_prefix: '[test]' }] } })
    await input('gchat-new-url').setValue(URL)
    await input('gchat-new-prefix').setValue('[test]')
    await wrapper.find('[data-testid="gchat-add-form"]').trigger('submit')
    await flushPromises()
    expect(api.put).toHaveBeenCalledWith(`${BASE}/alerts`, { webhook_url: URL, message_prefix: '[test]' })
    expect(input('gchat-new-url').element.value).toBe('')
    expect(wrapper.find('[data-testid="gchat-hook-alerts"]').exists()).toBe(true)
    expect(wrapper.html()).not.toContain('key=FAKE')
  })

  it('Send test posts to the test route and says the message asks people to ignore it', async () => {
    await mountWith([HOOK])
    api.post.mockResolvedValue({ data: { ok: true } })
    const btn = wrapper.findAll('button').find(b => b.text() === 'Send test')
    await btn.trigger('click')
    await flushPromises()
    expect(api.post).toHaveBeenCalledWith(`${BASE}/alerts/test`)
    expect(wrapper.find('[data-testid="gchat-notice"]').text()).toMatch(/ignore/)
  })

  it('a failed test shows the error next to the row', async () => {
    await mountWith([HOOK])
    api.post.mockRejectedValue({ response: { status: 502, data: { detail: 'Google Chat refused the message (HTTP 403)' } } })
    await wrapper.findAll('button').find(b => b.text() === 'Send test').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('HTTP 403')
  })

  it('Save changes is disabled until a setting changes, then sends only settings', async () => {
    await mountWith([HOOK])
    const save = () => wrapper.findAll('button').find(b => b.text() === 'Save changes')
    expect(save().attributes('disabled')).toBeDefined()
    await input('gchat-notify-alerts').setValue('high')
    api.put.mockResolvedValue({ data: { webhooks: [{ ...HOOK, notify_min_priority: 'high' }] } })
    await save().trigger('click')
    await flushPromises()
    expect(api.put).toHaveBeenCalledWith(`${BASE}/alerts`, { message_prefix: '', notify_min_priority: 'high' })
  })

  it('Remove asks first, focuses Cancel, and only the confirm deletes', async () => {
    await mountWith([HOOK])
    await wrapper.findAll('button').find(b => b.text() === 'Remove').trigger('click')
    await flushPromises()
    expect(api.delete).not.toHaveBeenCalled()
    expect(document.activeElement?.textContent?.trim()).toBe('Cancel')
    api.delete.mockResolvedValue({ data: { webhooks: [] } })
    await wrapper.findAll('button').find(b => b.text() === 'Remove webhook').trigger('click')
    await flushPromises()
    expect(api.delete).toHaveBeenCalledWith(`${BASE}/alerts`)
    expect(wrapper.find('[data-testid="gchat-empty"]').exists()).toBe(true)
  })
})
