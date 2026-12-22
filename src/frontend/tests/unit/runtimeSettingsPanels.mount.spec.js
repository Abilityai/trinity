// @vitest-environment jsdom
/**
 * Settings: the OpenCode provider panel and the default-runtime panel
 * (abilityai/trinity-enterprise#1383), mounted.
 *
 * Every control here is a store write that changes which runtime new agents
 * get or which provider they reach, so the tests drive the rendered panels
 * against a stubbed client and read the requests they send:
 *  - a key is checked BEFORE it is saved, a refused key is never saved, and a
 *    saved key is never shown back;
 *  - "not ready" names the reason and the fix, never a green badge;
 *  - a model or address that is not well-formed is named and not sent;
 *  - the default runtime is sent only when it changed, and a runtime that is
 *    not ready says whether creates will be refused;
 *  - a failed first load is LoadFailed, not an empty panel.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() }))
vi.mock('@/api', () => ({ default: api }))

import OpenCodeProviderPanel from '@/components/settings/OpenCodeProviderPanel.vue'
import ConfirmDialog from '@/components/ConfirmDialog.vue'
import DefaultRuntimePanel from '@/components/settings/DefaultRuntimePanel.vue'

const KEY = 'sk-or-v1-not-a-real-key'

const PROVIDER = (over = {}) => ({
  openrouter: { configured: false, masked: null, source: null },
  default_provider_base_url: null,
  default_model: null,
  effective_model: 'anthropic/claude-sonnet-5',
  ready: false,
  reason: "OpenCode would run 'anthropic/claude-sonnet-5', and this instance has no Anthropic API key.",
  fix: 'An admin adds an Anthropic API key under Settings.',
  ...over,
})
const SAVED = { configured: true, masked: 'sk-or-…-key', source: 'settings' }

const RUNTIMES = (defaultId = 'claude-code') => ({
  default: defaultId,
  runtimes: [
    { id: 'claude-code', label: 'Claude Code', needs: 'A Claude subscription or an Anthropic API key.', available: true, reason: null, fix: null, refused_when_unavailable: false },
    { id: 'opencode', label: 'OpenCode', needs: 'A model provider.', available: false, reason: 'This instance has no OpenRouter key.', fix: 'An admin adds the OpenRouter key under Settings.', refused_when_unavailable: true },
    { id: 'gemini-cli', label: 'Gemini CLI', needs: 'A Gemini API key.', available: false, reason: 'This instance has no Gemini API key.', fix: 'An admin adds the Gemini key under Settings.', refused_when_unavailable: false },
  ].map((r) => ({ ...r, is_default: r.id === defaultId })),
})

let w
let provider
let runtimes
function serve() {
  api.get.mockImplementation(async (url) => {
    if (url === '/api/settings/opencode-provider') return { data: provider }
    if (url === '/api/agents/runtimes') return { data: runtimes }
    throw new Error(`unexpected GET ${url}`)
  })
}
async function render(component) {
  w = mount(component, { attachTo: document.body })
  await flushPromises()
  return w
}
const at = (id) => w.find(`[data-testid="${id}"]`)
const sent = (verb) => api[verb].mock.calls.map(([url, body]) => [url, body])

beforeEach(() => {
  setActivePinia(createPinia())
  vi.clearAllMocks()
  provider = PROVIDER()
  runtimes = RUNTIMES()
  serve()
  api.post.mockResolvedValue({ data: { valid: true } })
  api.put.mockResolvedValue({ data: { success: true } })
  api.delete.mockResolvedValue({ data: { success: true } })
})
afterEach(() => { w?.unmount(); w = null; document.body.innerHTML = '' })

describe('OpenCodeProviderPanel', () => {
  it('says not ready with the reason and the fix, never a green badge', async () => {
    await render(OpenCodeProviderPanel)
    expect(at('opencode-provider-status').text()).toContain('Not ready')
    const readiness = at('opencode-provider-readiness').text()
    expect(readiness).toContain('this instance has no Anthropic API key')
    expect(readiness).toContain('An admin adds an Anthropic API key under Settings.')
    expect(readiness).toContain('creating an OpenCode agent without its own template is refused')
    expect(at('opencode-openrouter-status').text()).toBe('Not set.')
  })

  it('says ready with the model a new agent would run', async () => {
    provider = PROVIDER({ ready: true, reason: null, fix: null, effective_model: 'openrouter/meta/llama-4', openrouter: SAVED })
    await render(OpenCodeProviderPanel)
    expect(at('opencode-provider-status').text()).toContain('Ready')
    expect(at('opencode-provider-readiness').text()).toContain('openrouter/meta/llama-4')
  })

  it('names no model when agents run on the included models (trinity-enterprise#1350)', async () => {
    provider = PROVIDER({ ready: true, reason: null, fix: null, effective_model: null })
    await render(OpenCodeProviderPanel)
    expect(at('opencode-provider-status').text()).toContain('Ready')
    const readiness = at('opencode-provider-readiness').text()
    expect(readiness).toContain('runs on the models included with this instance')
    expect(readiness).not.toContain('null')
    expect(readiness).not.toContain("what that model's provider needs")
  })

  it('checks a key before saving it, then clears the field', async () => {
    await render(OpenCodeProviderPanel)
    await at('opencode-openrouter-input').setValue(` ${KEY} `)
    provider = PROVIDER({ openrouter: SAVED })
    await at('opencode-openrouter').find('form').trigger('submit')
    await flushPromises()

    expect(sent('post')).toEqual([['/api/settings/api-keys/openrouter/test', { api_key: KEY }]])
    expect(sent('put')).toEqual([['/api/settings/api-keys/openrouter', { api_key: KEY }]])
    expect(api.post.mock.invocationCallOrder[0]).toBeLessThan(api.put.mock.invocationCallOrder[0])
    expect(at('opencode-openrouter-input').element.value).toBe('')
    expect(at('opencode-openrouter-status').text()).toBe('OpenRouter accepted the key, and it is saved.')
  })

  it('does not save a key the provider refused, and names why', async () => {
    api.post.mockResolvedValue({ data: { valid: false, error: 'OpenRouter rejected this key. Copy it again from openrouter.ai/keys.' } })
    await render(OpenCodeProviderPanel)
    await at('opencode-openrouter-input').setValue(KEY)
    await at('opencode-openrouter').find('form').trigger('submit')
    await flushPromises()

    expect(api.put).not.toHaveBeenCalled()
    expect(w.text()).toContain('OpenRouter rejected this key.')
    expect(at('opencode-openrouter-input').element.value).toBe(KEY)
  })

  it('does not send a key with a space in it', async () => {
    await render(OpenCodeProviderPanel)
    await at('opencode-openrouter-input').setValue('sk-or-v1 broken')
    await at('opencode-openrouter').find('form').trigger('submit')
    await flushPromises()
    expect(api.post).not.toHaveBeenCalled()
    expect(w.text()).toContain('has no spaces in it')
  })

  it('never shows a saved key back, masked or whole', async () => {
    provider = PROVIDER({ openrouter: SAVED })
    await render(OpenCodeProviderPanel)
    expect(at('opencode-openrouter-status').text()).toBe('A key is saved. It is not shown again.')
    expect(w.html()).not.toContain(SAVED.masked)
    expect(at('opencode-openrouter-input').element.value).toBe('')
    expect(at('opencode-openrouter-input').attributes('type')).toBe('password')
  })

  it('checks the saved key without sending one, and reports a refusal as a warning', async () => {
    provider = PROVIDER({ openrouter: SAVED })
    await render(OpenCodeProviderPanel)
    await at('opencode-openrouter-check').trigger('click')
    await flushPromises()
    expect(sent('post')).toEqual([['/api/settings/api-keys/openrouter/test', { api_key: '' }]])
    expect(at('opencode-openrouter-status').text()).toBe('OpenRouter accepted the saved key.')

    api.post.mockResolvedValue({ data: { valid: false, error: 'OpenRouter rejected this key.' } })
    await at('opencode-openrouter-check').trigger('click')
    await flushPromises()
    expect(at('opencode-openrouter-status').text()).toBe('OpenRouter rejected this key.')
    expect(api.put).not.toHaveBeenCalled()
  })

  it('offers Remove only for a key saved here, and offers no check with no key', async () => {
    await render(OpenCodeProviderPanel)
    expect(at('opencode-openrouter-remove').exists()).toBe(false)
    expect(at('opencode-openrouter-check').exists()).toBe(false)
    w.unmount()

    setActivePinia(createPinia())
    provider = PROVIDER({ openrouter: { configured: true, masked: 'x', source: 'env' } })
    await render(OpenCodeProviderPanel)
    expect(at('opencode-openrouter-remove').exists()).toBe(false)
    expect(at('opencode-openrouter-check').exists()).toBe(true)
    expect(at('opencode-openrouter-status').text()).toContain('set in the server environment')
    w.unmount()

    setActivePinia(createPinia())
    provider = PROVIDER({ openrouter: SAVED })
    await render(OpenCodeProviderPanel)
    // Removing the key stops every new OpenCode create: it asks first.
    await at('opencode-openrouter-remove').trigger('click')
    await flushPromises()
    expect(sent('delete')).toEqual([])
    const confirm = w.findComponent(ConfirmDialog)
    expect(confirm.props('visible')).toBe(true)
    expect(confirm.props('message')).toContain('New OpenCode agents cannot be created')

    // The busy state is Remove's own, never the save button's.
    let finish
    api.delete.mockImplementation(() => new Promise((resolve) => { finish = resolve }))
    confirm.vm.$emit('confirm')
    await flushPromises()
    expect(sent('delete')).toEqual([['/api/settings/api-keys/openrouter', undefined]])
    expect(at('opencode-openrouter-remove').text()).toContain('Removing…')
    expect(at('opencode-openrouter-save').text()).not.toContain('Removing…')
    finish({ data: {} })
    await flushPromises()
  })

  it('saves a well-formed default model, and names a malformed one without sending it', async () => {
    await render(OpenCodeProviderPanel)
    expect(at('opencode-default-model-save').attributes('disabled')).toBeDefined()

    await at('opencode-default-model-input').setValue('claude-sonnet-5')
    await at('opencode-default-model').find('form').trigger('submit')
    await flushPromises()
    expect(api.put).not.toHaveBeenCalled()
    expect(w.text()).toContain('Write the model as provider/model')

    await at('opencode-default-model-input').setValue(' openrouter/meta/llama-4 ')
    await at('opencode-default-model').find('form').trigger('submit')
    await flushPromises()
    expect(sent('put')).toEqual([['/api/settings/opencode-provider/default-model', { model: 'openrouter/meta/llama-4' }]])
  })

  it('clears a saved default model with an empty value', async () => {
    provider = PROVIDER({ default_model: 'ollama/qwen3.6:27b' })
    await render(OpenCodeProviderPanel)
    expect(at('opencode-default-model-input').element.value).toBe('ollama/qwen3.6:27b')
    await at('opencode-default-model-input').setValue('')
    await at('opencode-default-model').find('form').trigger('submit')
    await flushPromises()
    expect(sent('put')).toEqual([['/api/settings/opencode-provider/default-model', { model: '' }]])
  })

  it('saves a full Ollama address, and names one with no scheme without sending it', async () => {
    await render(OpenCodeProviderPanel)
    await at('opencode-base-url-input').setValue('ollama.example.com:11434')
    await at('opencode-base-url').find('form').trigger('submit')
    await flushPromises()
    expect(api.put).not.toHaveBeenCalled()
    expect(w.text()).toContain('Write the full address with http:// or https://')

    await at('opencode-base-url-input').setValue('http://ollama.example.com:11434')
    await at('opencode-base-url').find('form').trigger('submit')
    await flushPromises()
    expect(sent('put')).toEqual([['/api/settings/opencode-provider/base-url', { base_url: 'http://ollama.example.com:11434' }]])
  })

  it("shows the server's reason when a save is refused", async () => {
    api.put.mockRejectedValue({ response: { status: 400, data: { detail: "OpenCode model 'a/b c' has a space in it." } } })
    await render(OpenCodeProviderPanel)
    await at('opencode-default-model-input').setValue('a/b')
    await at('opencode-default-model').find('form').trigger('submit')
    await flushPromises()
    expect(w.text()).toContain("OpenCode model 'a/b c' has a space in it.")
  })

  it('a failed first load is LoadFailed, and retry reads again', async () => {
    api.get.mockRejectedValue({ response: { status: 500, data: { detail: 'boom' } } })
    await render(OpenCodeProviderPanel)
    expect(w.text()).toContain("Couldn't load the OpenCode provider settings")
    expect(at('opencode-openrouter').exists()).toBe(false)
    expect(at('opencode-provider-status').exists()).toBe(false)

    serve()
    await w.find('button').trigger('click')
    await flushPromises()
    expect(at('opencode-openrouter').exists()).toBe(true)
  })
})

describe('DefaultRuntimePanel', () => {
  it('shows the saved default and what it needs, with nothing to save', async () => {
    await render(DefaultRuntimePanel)
    expect(at('default-runtime-select').element.value).toBe('claude-code')
    expect(at('default-runtime-select').findAll('option').map((o) => o.text())).toEqual(['Claude Code', 'OpenCode', 'Gemini CLI'])
    expect(at('default-runtime-needs').text()).toBe('Needs: A Claude subscription or an Anthropic API key.')
    expect(at('default-runtime-save').attributes('disabled')).toBeDefined()
    await w.find('form').trigger('submit')
    await flushPromises()
    expect(api.put).not.toHaveBeenCalled()
  })

  it('says creates will be refused before OpenCode with no provider is saved as the default', async () => {
    await render(DefaultRuntimePanel)
    await at('default-runtime-select').setValue('opencode')
    const needs = at('default-runtime-needs').text()
    expect(needs).toContain('This instance has no OpenRouter key. An admin adds the OpenRouter key under Settings.')
    expect(needs).toContain('creating an agent is refused until that is fixed')

    await at('default-runtime-select').setValue('gemini-cli')
    expect(at('default-runtime-needs').text()).toContain('Agents are still created, and say what is missing on their first turn.')
  })

  it('sends the chosen runtime and shows it as saved', async () => {
    api.put.mockResolvedValue({ data: { success: true, runtime: 'opencode', runtimes: RUNTIMES('opencode').runtimes } })
    await render(DefaultRuntimePanel)
    await at('default-runtime-select').setValue('opencode')
    await w.find('form').trigger('submit')
    await flushPromises()
    expect(sent('put')).toEqual([['/api/settings/agent-defaults/runtime', { runtime: 'opencode' }]])
    expect(at('default-runtime-select').element.value).toBe('opencode')
    expect(at('default-runtime-save').attributes('disabled')).toBeDefined()
  })

  it("keeps the choice and shows the server's reason when the save is refused", async () => {
    api.put.mockRejectedValue({ response: { status: 400, data: { detail: "Unknown runtime 'opencode'." } } })
    await render(DefaultRuntimePanel)
    await at('default-runtime-select').setValue('opencode')
    await w.find('form').trigger('submit')
    await flushPromises()
    expect(w.find('[data-testid="inline-error"]').text()).toContain("Unknown runtime 'opencode'.")
    expect(at('default-runtime-select').element.value).toBe('opencode')
  })

  it('a failed first load is LoadFailed, not an empty select', async () => {
    api.get.mockRejectedValue({ response: { status: 500, data: { detail: 'boom' } } })
    await render(DefaultRuntimePanel)
    expect(w.text()).toContain("Couldn't load the runtimes")
    expect(at('default-runtime-select').exists()).toBe(false)
  })
})
