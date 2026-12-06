// @vitest-environment jsdom
/**
 * GCHAT-001 — the Google Chat channel panel.
 *  - first load shows a skeleton, never the connect form (loading ≠ empty);
 *  - a failed read renders LoadFailed, a 404/403 the owner-only note — never the
 *    connect form, which would claim "not configured";
 *  - Connect sends the key once, clears it from the page either way, and turns
 *    allow-list textareas into arrays;
 *  - a failed verb lands in an InlineError and keeps the form;
 *  - settings save only the binding's switches and lists, never the key;
 *  - Disconnect asks first, and only the confirm deletes.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() }))
vi.mock('@/api', () => ({ default: api }))

import GoogleChatChannelPanel from '@/components/GoogleChatChannelPanel.vue'
import { linesOf, errorText } from '@/stores/googleChat'

const AGENT = 'ops-agent'
const URL_BASE = '/api/agents/ops-agent/google-chat'
const BOUND = (over) => ({
  agent_name: AGENT, configured: true,
  service_account_email: 'trinity-chat@example-project.iam.gserviceaccount.com',
  project_id: 'example-project', subscription: 'projects/example-project/subscriptions/chat-events',
  allowed_spaces: ['spaces/AAAAalerts'], allowed_emails: [], allow_direct_messages: true,
  allow_proactive: false, enabled: true, last_error: null, last_event_at: null, transport_running: true,
  ...over,
})

beforeEach(() => {
  setActivePinia(createPinia())
  Object.values(api).forEach((f) => f.mockReset())
})

async function render() {
  const w = mount(GoogleChatChannelPanel, { props: { agentName: AGENT } })
  await flushPromises()
  return w
}
const byTest = (w, id) => w.find(`[data-testid="${id}"]`)
const button = (w, text) => w.findAll('button').find((b) => b.text().includes(text))

describe('GoogleChatChannelPanel states', () => {
  it('shows a skeleton before the first answer, not the connect form', async () => {
    api.get.mockReturnValue(new Promise(() => {}))
    const w = mount(GoogleChatChannelPanel, { props: { agentName: AGENT } })
    await Promise.resolve()
    expect(w.find('[aria-busy="true"]').exists()).toBe(true)
    expect(byTest(w, 'google-chat-connect-form').exists()).toBe(false)
  })

  it('a failed read is LoadFailed, not "not configured"', async () => {
    api.get.mockRejectedValue({ response: { status: 500, data: { detail: 'boom' } } })
    const w = await render()
    expect(w.text()).toContain("Couldn't load the Google Chat binding")
    expect(byTest(w, 'google-chat-connect-form').exists()).toBe(false)
  })

  it('a 404 tells a non-owner who can manage it', async () => {
    api.get.mockRejectedValue({ response: { status: 404, data: { detail: 'Agent not found' } } })
    const w = await render()
    expect(byTest(w, 'google-chat-denied').exists()).toBe(true)
  })

  it('an unbound agent gets the connect form', async () => {
    api.get.mockResolvedValue({ data: { agent_name: AGENT, configured: false } })
    const w = await render()
    expect(byTest(w, 'google-chat-connect-form').exists()).toBe(true)
  })

  it('a bound agent shows the account, subscription and status', async () => {
    api.get.mockResolvedValue({ data: BOUND({ last_error: 'Pub/Sub pull failed: 403' }) })
    const w = await render()
    expect(byTest(w, 'google-chat-connected').text()).toContain('chat-events')
    expect(byTest(w, 'google-chat-status').text()).toBe('Needs attention')
    expect(byTest(w, 'google-chat-last-error').text()).toContain('403')
    expect(w.text()).not.toContain('PRIVATE KEY')
  })
})

describe('GoogleChatChannelPanel verbs', () => {
  async function fillConnect(w) {
    await w.find('textarea').setValue('{"type":"service_account"}')
    await w.find('#google-chat-project').setValue('example-project')
    await w.find('#google-chat-subscription').setValue('chat-events')
    const areas = w.findAll('textarea')
    await areas[1].setValue('spaces/AAAAalerts\nBBBB, spaces/AAAAalerts')
    await areas[2].setValue('Dana@example.com')
  }

  it('connect posts the key once, then clears it from the page', async () => {
    api.get.mockResolvedValue({ data: { agent_name: AGENT, configured: false } })
    api.put.mockResolvedValue({ data: BOUND() })
    const w = await render()
    await fillConnect(w)
    await byTest(w, 'google-chat-connect-form').trigger('submit')
    await flushPromises()
    expect(api.put).toHaveBeenCalledTimes(1)
    const [url, body] = api.put.mock.calls[0]
    expect(url).toBe(URL_BASE)
    expect(body.service_account_key).toBe('{"type":"service_account"}')
    expect(body.allowed_spaces).toEqual(['spaces/AAAAalerts', 'BBBB'])
    expect(body.allowed_emails).toEqual(['Dana@example.com'])
    expect(body.allow_proactive).toBe(false)
    expect(byTest(w, 'google-chat-connected').exists()).toBe(true)
  })

  it('a refused connect shows the reason and keeps the form, without the key', async () => {
    api.get.mockResolvedValue({ data: { agent_name: AGENT, configured: false } })
    api.put.mockRejectedValue({ response: { status: 400, data: { detail: 'Grant the service account Pub/Sub Subscriber.' } } })
    const w = await render()
    await fillConnect(w)
    await byTest(w, 'google-chat-connect-form').trigger('submit')
    await flushPromises()
    expect(w.text()).toContain('Pub/Sub Subscriber')
    expect(byTest(w, 'google-chat-connect-form').exists()).toBe(true)
    expect(w.find('textarea').element.value).toBe('')
  })

  it('saving settings sends lists and switches, never a key', async () => {
    api.get.mockResolvedValue({ data: BOUND() })
    api.put.mockImplementation((url, body) => Promise.resolve({ data: BOUND({ allow_proactive: body.allow_proactive }) }))
    const w = await render()
    const toggles = w.findAll('[role="switch"]')
    await toggles[1].trigger('click')
    await w.find('form').trigger('submit')
    await flushPromises()
    const [url, body] = api.put.mock.calls[0]
    expect(url).toBe(`${URL_BASE}/settings`)
    expect(body.allow_proactive).toBe(true)
    expect(body.allowed_spaces).toEqual(['spaces/AAAAalerts'])
    expect('service_account_key' in body).toBe(false)
    expect(byTest(w, 'google-chat-notice').text()).toContain('saved')
  })

  it('disconnect asks first; only the confirm deletes', async () => {
    api.get.mockResolvedValue({ data: BOUND() })
    api.delete.mockResolvedValue({ data: {} })
    const w = mount(GoogleChatChannelPanel, { props: { agentName: AGENT }, attachTo: document.body })
    await flushPromises()
    await button(w, 'Disconnect').trigger('click')
    await flushPromises()
    expect(api.delete).not.toHaveBeenCalled()
    const confirm = [...document.body.querySelectorAll('button')].filter((b) => b.textContent.trim() === 'Disconnect').pop()
    confirm.click()
    await flushPromises()
    expect(api.delete).toHaveBeenCalledWith(URL_BASE)
    expect(byTest(w, 'google-chat-connect-form').exists()).toBe(true)
    w.unmount()
  })
})

describe('googleChat store helpers', () => {
  it('linesOf trims, splits on newlines and commas, and de-duplicates', () => {
    expect(linesOf(' a \n\nb, a ')).toEqual(['a', 'b'])
    expect(linesOf('')).toEqual([])
  })
  it('errorText reads string and coded details', () => {
    expect(errorText({ response: { data: { detail: 'x' } } }, 'f')).toBe('x')
    expect(errorText({ response: { data: { detail: { code: 'c', message: 'm' } } } }, 'f')).toBe('m')
    expect(errorText({}, 'f')).toBe('f')
  })
})
