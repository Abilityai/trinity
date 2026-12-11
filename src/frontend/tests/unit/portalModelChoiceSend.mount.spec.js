// @vitest-environment jsdom
/**
 * #5086: a model chosen in the composer is the model the next send carries.
 *
 * The choice lives in the user's server preference record, and the preferences
 * store writes it 800 ms after the change. The composer read only what the
 * server had confirmed, so a message sent inside that window (plus the round
 * trip) ran on the previous model while the control showed the new one.
 *
 * Mounted: the real PortalConversation and the real preferences store, with the
 * HTTP client and the portal store's dispatch stubbed.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

vi.mock('axios', () => {
  const client = () => ({
    get: vi.fn(() => Promise.resolve({ data: {} })), post: vi.fn(() => Promise.resolve({ data: {} })),
    put: vi.fn(), patch: vi.fn(), delete: vi.fn(),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    defaults: { headers: { common: {} } },
  })
  return { default: Object.assign(client(), { create: client }) }
})

import axios from 'axios'
import PortalConversation from '@/components/portal/PortalConversation.vue'
import { useAuthStore } from '@/stores/auth'
import { useClientPortalStore } from '@/stores/clientPortal'
import { useUserPreferencesStore } from '@/stores/userPreferences'

globalThis.ResizeObserver = globalThis.ResizeObserver || class {
  observe() {} unobserve() {} disconnect() {}
}

const PICKER = '[data-testid="portal-model-picker"]'
const SONNET = 'claude-sonnet-5-5'
const HAIKU = 'claude-haiku-5-5'
const AGENT = {
  name: 'scout', playbooks: [], pulls_turns: false,
  model_default: { model: SONNET, label: 'Claude Sonnet 5.5' },
}
const token = (sub) => `h.${btoa(JSON.stringify({ sub }))}.s`

let wrapper
let store
let prefs
beforeEach(async () => {
  vi.useFakeTimers()
  document.body.innerHTML = ''
  setActivePinia(createPinia())
  Object.assign(useAuthStore(), { token: token('u1'), isAuthenticated: true })
  axios.get.mockImplementation((url) => Promise.resolve({
    data: url === '/api/users/me/preferences'
      ? { preferences: { workspace_model: { value: { scout: SONNET }, updated_at: 't0' } } }
      : {},
  }))
  axios.put.mockReset()
  axios.put.mockImplementation(() => Promise.resolve({ data: { updated_at: 't1' } }))
  store = useClientPortalStore()
  store.modelOptions = [
    { id: SONNET, tier: 'Balanced', label: 'Claude Sonnet 5.5' },
    { id: HAIKU, tier: 'Fastest', label: 'Claude Haiku 5.5' },
  ]
  store.fetchHistory = vi.fn(async () => ({ sessionId: 's1', messages: [] }))
  store.streamPortalExecution = vi.fn(() => new Promise(() => {}))
  store.startPortalChat = vi.fn(async () => ({ execution_id: 'e1', session_id: 's1' }))
  prefs = useUserPreferencesStore()
  wrapper = mount(PortalConversation, {
    props: { agent: AGENT, sessionId: 's1' },
    global: { renderStubDefaultSlot: true },
    attachTo: document.body,
  })
  await flushPromises()
})
afterEach(() => {
  wrapper?.unmount()
  wrapper = null
  vi.useRealTimers()
})

const picker = () => wrapper.find(PICKER)
async function send() {
  await wrapper.find('textarea').setValue('hello again')
  await wrapper.find('form').trigger('submit')
  await flushPromises()
  return store.startPortalChat.mock.calls.at(-1)[3].model
}

describe('#5086: sending right after changing the model', () => {
  it('uses the new model before the debounced write has left', async () => {
    expect(picker().element.value).toBe(SONNET)
    await picker().setValue(HAIKU)
    expect(axios.put).not.toHaveBeenCalled()
    expect(await send()).toBe(HAIKU)
  })

  it('uses the new model while the write is still in flight', async () => {
    axios.put.mockImplementation(() => new Promise(() => {}))
    await picker().setValue(HAIKU)
    await vi.advanceTimersByTimeAsync(800)
    expect(axios.put).toHaveBeenCalledTimes(1)
    expect(await send()).toBe(HAIKU)
  })

  it('keeps the newest choice when an older write answers late', async () => {
    let answer
    axios.put.mockImplementationOnce(() => new Promise((resolve) => { answer = resolve }))
    await picker().setValue(HAIKU)
    await vi.advanceTimersByTimeAsync(800)
    await picker().setValue('')
    answer({ data: { updated_at: 't1' } })
    await flushPromises()
    expect(picker().element.value).toBe('')
    expect(await send()).toBe('')
  })

  it('keeps showing and sending the choice when the write fails', async () => {
    axios.put.mockImplementation(() => Promise.reject({ response: { status: 500 } }))
    await picker().setValue(HAIKU)
    await vi.advanceTimersByTimeAsync(800)
    expect(picker().element.value).toBe(HAIKU)
    expect(await send()).toBe(HAIKU)
  })

  it('does not carry an unsaved choice over to another sign-in', async () => {
    await picker().setValue(HAIKU)
    useAuthStore().token = token('u2')
    expect(prefs.latest('workspace_model')).toBeUndefined()
  })
})
