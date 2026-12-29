// @vitest-environment jsdom
/**
 * The owner's own model provider row (trinity-enterprise#1385), mounted over a
 * stubbed agents store. Pinned here:
 *   - a first read shows the placeholder, then "None" or the saved provider;
 *   - Set opens the form; Save sends the trimmed id and address, shows the
 *     saved value and reports a pending restart only when the backend says so;
 *   - a named refusal lands under the field it is about and keeps the form;
 *   - Remove goes through the confirm, then clears and reports;
 *   - a failed first read says so and offers Try again, never "None".
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

vi.mock('axios', () => {
  const instance = {
    get: async () => ({ data: {} }), post: async () => ({ data: {} }),
    put: async () => ({ data: {} }), delete: async () => ({ data: {} }),
    defaults: { headers: { common: {} } },
    interceptors: { request: { use() {} }, response: { use() {} } },
  }
  instance.create = () => instance
  return { default: instance }
})

import OwnProviderRow from '../../src/components/agent-settings/OwnProviderRow.vue'
import { useAgentsStore } from '../../src/stores/agents'
import { useAgentRestartStore } from '../../src/stores/agentRestart'

const SAVED = { id: 'lmstudio', base_url: 'http://192.0.2.10:1234/v1' }
let wrapper
let store
let restart

function refusal(field, message) {
  const e = new Error('400')
  e.response = { status: 400, data: { detail: { code: 'opencode_provider_refused', field, message } } }
  return e
}

async function open(read) {
  setActivePinia(createPinia())
  store = useAgentsStore()
  restart = useAgentRestartStore()
  store.getOpenCodeProvider = vi.fn(read)
  store.setOpenCodeProvider = vi.fn()
  store.clearOpenCodeProvider = vi.fn()
  vi.spyOn(restart, 'report')
  wrapper = mount(OwnProviderRow, {
    props: { agentName: 'alpha', notify: vi.fn() },
    attachTo: document.body,
  })
}

const q = (id) => wrapper.find(`[data-testid="${id}"]`)
// The text a field's `aria-describedby` points at: its error, else its help.
const describedBy = (id) => document.getElementById(q(id).attributes('aria-describedby'))?.textContent || ''

beforeEach(() => { document.body.innerHTML = '' })
afterEach(() => { wrapper?.unmount() })

describe('OwnProviderRow', () => {
  it('shows the placeholder, then None with a Set action', async () => {
    let resolve
    await open(() => new Promise((r) => { resolve = r }))
    expect(wrapper.find('[aria-busy="true"]').exists()).toBe(true)
    expect(q('own-provider-none').exists()).toBe(false)
    resolve({ provider: null })
    await flushPromises()
    expect(q('own-provider-none').text()).toBe('None')
    expect(q('own-provider-edit').text()).toBe('Set')
    expect(q('own-provider-remove').exists()).toBe(false)
  })

  it('shows a saved provider with Change and Remove', async () => {
    await open(async () => ({ provider: SAVED }))
    await flushPromises()
    expect(q('own-provider-value').text()).toBe('lmstudio → http://192.0.2.10:1234/v1')
    expect(q('own-provider-edit').text()).toBe('Change')
    expect(q('own-provider-remove').exists()).toBe(true)
  })

  it('a failed first read says so, not None', async () => {
    await open(async () => { throw new Error('500') })
    await flushPromises()
    expect(q('own-provider-none').exists()).toBe(false)
    expect(wrapper.text()).toContain("Couldn't read this agent's own provider.")
    expect(wrapper.text()).toContain('Try again')
  })

  it('saves the trimmed values and reports the restart the backend asks for', async () => {
    await open(async () => ({ provider: null }))
    await flushPromises()
    await q('own-provider-edit').trigger('click')
    await q('own-provider-id').setValue('  lmstudio ')
    await q('own-provider-url').setValue(' http://192.0.2.10:1234/v1 ')
    expect(wrapper.text()).toContain('OPENCODE_PROVIDER_LMSTUDIO_API_KEY')
    store.setOpenCodeProvider.mockResolvedValue({ provider: SAVED, restart_required: true })
    await q('own-provider-form').trigger('submit')
    await flushPromises()
    expect(store.setOpenCodeProvider).toHaveBeenCalledWith('alpha', SAVED)
    expect(q('own-provider-form').exists()).toBe(false)
    expect(q('own-provider-value').text()).toContain('lmstudio')
    expect(restart.report).toHaveBeenCalledWith('alpha', 'own-provider', 'Model provider', true)
  })

  it('a stopped agent is not reported as waiting for a restart', async () => {
    await open(async () => ({ provider: null }))
    await flushPromises()
    await q('own-provider-edit').trigger('click')
    await q('own-provider-id').setValue('lmstudio')
    await q('own-provider-url').setValue('http://192.0.2.10:1234/v1')
    store.setOpenCodeProvider.mockResolvedValue({ provider: SAVED, restart_required: false })
    await q('own-provider-form').trigger('submit')
    await flushPromises()
    expect(restart.report).toHaveBeenCalledWith('alpha', 'own-provider', 'Model provider', false)
  })

  it('a refusal lands under its field and keeps the form open', async () => {
    await open(async () => ({ provider: null }))
    await flushPromises()
    await q('own-provider-edit').trigger('click')
    await q('own-provider-id').setValue('anthropic')
    await q('own-provider-url').setValue('http://192.0.2.10:1234/v1')
    store.setOpenCodeProvider.mockRejectedValue(refusal('id', "'anthropic' is a provider Trinity sets up itself."))
    await q('own-provider-form').trigger('submit')
    await flushPromises()
    expect(q('own-provider-form').exists()).toBe(true)
    expect(describedBy('own-provider-id')).toContain("'anthropic' is a provider Trinity sets up itself.")
    expect(describedBy('own-provider-url')).not.toContain('Trinity sets up')
    expect(restart.report).not.toHaveBeenCalled()
  })

  it('Save is disabled until both fields are filled', async () => {
    await open(async () => ({ provider: null }))
    await flushPromises()
    await q('own-provider-edit').trigger('click')
    expect(q('own-provider-save').attributes('disabled')).toBeDefined()
    await q('own-provider-id').setValue('lmstudio')
    expect(q('own-provider-save').attributes('disabled')).toBeDefined()
    await q('own-provider-url').setValue('http://192.0.2.10:1234/v1')
    expect(q('own-provider-save').attributes('disabled')).toBeUndefined()
  })

  it('Remove asks first, then clears', async () => {
    await open(async () => ({ provider: SAVED }))
    await flushPromises()
    await q('own-provider-remove').trigger('click')
    await flushPromises()
    expect(store.clearOpenCodeProvider).not.toHaveBeenCalled()
    const confirm = [...document.body.querySelectorAll('button')].find((b) => b.textContent.trim() === 'Remove provider')
    expect(confirm).toBeTruthy()
    store.clearOpenCodeProvider.mockResolvedValue({ provider: null, restart_required: true })
    confirm.click()
    await flushPromises()
    expect(store.clearOpenCodeProvider).toHaveBeenCalledWith('alpha')
    expect(q('own-provider-none').text()).toBe('None')
    expect(restart.report).toHaveBeenCalledWith('alpha', 'own-provider', 'Model provider', true)
  })
})
