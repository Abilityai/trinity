// @vitest-environment jsdom
/**
 * The owner's own model provider row (trinity-enterprise#1385), mounted over a
 * stubbed agents store. Pinned here:
 *   - a first read shows the placeholder, then "None" or the saved provider;
 *   - Set opens the form; Save sends the trimmed id and address, shows the
 *     saved value and reports a pending restart only when the backend says so;
 *   - a named refusal lands under the field it is about and keeps the form;
 *   - Remove goes through the confirm, then clears and reports;
 *   - a failed first read says so and offers Try again, never "None";
 *   - a built-in provider's account (trinity-enterprise#1914): picking one in
 *     the list swaps the form for that provider's own fields, Save sends
 *     `{id, settings}` and nothing of the other shape, and a saved account opens
 *     on its own form;
 *   - Set and Change put the keyboard in this form's first field (#5568).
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
const field = (name, label, required = true) => ({ name, label, required, placeholder: `my-${name}` })
const BUILTIN = [
  { id: 'amazon-bedrock', label: 'Amazon Bedrock', credentials: 'AWS_BEARER_TOKEN_BEDROCK', fields: [field('region', 'Region')] },
  { id: 'google-vertex', label: 'Google Vertex AI', credentials: 'GOOGLE_APPLICATION_CREDENTIALS', fields: [field('project', 'Project'), field('location', 'Location', false)] },
]
const VERTEX = { id: 'google-vertex', settings: { project: 'my-project', location: 'europe-west1' } }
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

  it('Set moves focus to the first field of its own form, not of another open one (#5568)', async () => {
    const other = document.createElement('form')
    other.innerHTML = '<input data-testid="other-row-input">'
    document.body.prepend(other)
    await open(async () => ({ provider: null }))
    await flushPromises()
    await q('own-provider-edit').trigger('click')
    await flushPromises()
    expect(document.activeElement).toBe(q('own-provider-id').element)
  })

  it('a saved value is shown whole, with no cut-off (#5568)', async () => {
    await open(async () => ({ provider: SAVED }))
    await flushPromises()
    const classes = q('own-provider-value').classes()
    expect(classes).toContain('break-words')
    expect(classes.filter((c) => /truncate|line-clamp|overflow-|text-ellipsis|nowrap/.test(c))).toEqual([])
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

  describe('a built-in provider', () => {
    const openForm = async (provider = null) => {
      await open(async () => ({ provider, builtin_providers: BUILTIN }))
      await flushPromises()
      await q('own-provider-edit').trigger('click')
    }

    it('starts on the endpoint form and lists the built-in providers after it', async () => {
      await openForm()
      const options = q('own-provider-kind').findAll('option').map((o) => o.text())
      expect(options).toEqual(['OpenAI-compatible endpoint', 'Amazon Bedrock', 'Google Vertex AI'])
      expect(q('own-provider-id').exists()).toBe(true)
    })

    it('swaps in the picked provider\'s fields and says where its key goes', async () => {
      await openForm()
      await q('own-provider-kind').setValue('google-vertex')
      expect(q('own-provider-id').exists()).toBe(false)
      expect(q('own-provider-url').exists()).toBe(false)
      expect(q('own-provider-field-project').exists()).toBe(true)
      expect(wrapper.text()).toContain('Location (optional)')
      expect(wrapper.text()).toContain('GOOGLE_APPLICATION_CREDENTIALS')
      expect(wrapper.text()).toContain('google-vertex/')
      expect(wrapper.text()).not.toContain('OPENCODE_PROVIDER_')
      await q('own-provider-kind').setValue('')
      expect(q('own-provider-id').exists()).toBe(true)
    })

    it('shows every name from `.env` in the note as code, and the words between them as text', async () => {
      const keys = 'AWS_BEARER_TOKEN_BEDROCK, or AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY'
      await open(async () => ({ provider: null, builtin_providers: [{ ...BUILTIN[0], credentials: keys }] }))
      await flushPromises()
      await q('own-provider-edit').trigger('click')
      await q('own-provider-kind').setValue('amazon-bedrock')
      const note = q('own-provider-account-note')
      expect(note.findAll('code').map((c) => c.text())).toEqual([
        'amazon-bedrock/', 'AWS_BEARER_TOKEN_BEDROCK', 'AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY',
      ])
      expect(note.text()).toContain(`Credentials pane: ${keys}. The agent`)
    })

    it('saves only the filled fields, trimmed, and no address', async () => {
      await openForm()
      await q('own-provider-id').setValue('lmstudio')
      await q('own-provider-url').setValue('http://192.0.2.10:1234/v1')
      await q('own-provider-kind').setValue('google-vertex')
      expect(q('own-provider-save').attributes('disabled')).toBeDefined()
      await q('own-provider-field-location').setValue('  ')
      expect(q('own-provider-save').attributes('disabled')).toBeDefined()
      await q('own-provider-field-project').setValue(' my-project ')
      expect(q('own-provider-save').attributes('disabled')).toBeUndefined()
      store.setOpenCodeProvider.mockResolvedValue({ provider: VERTEX, builtin_providers: BUILTIN, restart_required: true })
      await q('own-provider-form').trigger('submit')
      await flushPromises()
      expect(store.setOpenCodeProvider).toHaveBeenCalledWith('alpha', { id: 'google-vertex', settings: { project: 'my-project' } })
      expect(q('own-provider-value').text()).toBe('google-vertex → my-project, europe-west1')
      expect(restart.report).toHaveBeenCalledWith('alpha', 'own-provider', 'Model provider', true)
    })

    it('a value typed for one provider is not carried to another', async () => {
      const both = [BUILTIN[1], { ...BUILTIN[1], id: 'google-vertex-anthropic', label: 'Vertex (Anthropic)' }]
      await open(async () => ({ provider: null, builtin_providers: both }))
      await flushPromises()
      await q('own-provider-edit').trigger('click')
      await q('own-provider-kind').setValue('google-vertex')
      await q('own-provider-field-project').setValue('my-project')
      await q('own-provider-kind').setValue('google-vertex-anthropic')
      expect(q('own-provider-field-project').element.value).toBe('')
    })

    it('a saved account opens on its own form with its values', async () => {
      await openForm(VERTEX)
      expect(q('own-provider-kind').element.value).toBe('google-vertex')
      expect(q('own-provider-field-project').element.value).toBe('my-project')
      expect(q('own-provider-field-location').element.value).toBe('europe-west1')
      // going to the endpoint form does not offer the built-in id as a name
      await q('own-provider-kind').setValue('')
      expect(q('own-provider-id').element.value).toBe('')
    })

    it.each([['Set', null], ['Change', VERTEX]])('%s moves focus to the list, the form\'s first field (#5568)', async (verb, provider) => {
      await open(async () => ({ provider, builtin_providers: BUILTIN }))
      await flushPromises()
      expect(q('own-provider-edit').text()).toBe(verb)
      await q('own-provider-edit').trigger('click')
      await flushPromises()
      expect(document.activeElement).toBe(q('own-provider-kind').element)
    })

    it('a refusal lands under the field it is about', async () => {
      await openForm()
      await q('own-provider-kind').setValue('google-vertex')
      await q('own-provider-field-project').setValue('a/b')
      store.setOpenCodeProvider.mockRejectedValue(refusal('project', 'Write the project on its own.'))
      await q('own-provider-form').trigger('submit')
      await flushPromises()
      expect(describedBy('own-provider-field-project')).toContain('Write the project on its own.')
      expect(q('own-provider-form').exists()).toBe(true)
      await q('own-provider-kind').setValue('amazon-bedrock')
      expect(wrapper.text()).not.toContain('Write the project on its own.')
    })

    it('a refusal about the provider itself shows under the list', async () => {
      await openForm()
      await q('own-provider-kind').setValue('amazon-bedrock')
      await q('own-provider-field-region').setValue('eu-central-1')
      store.setOpenCodeProvider.mockRejectedValue(refusal('id', 'Pick one of these providers.'))
      await q('own-provider-form').trigger('submit')
      await flushPromises()
      expect(describedBy('own-provider-kind')).toContain('Pick one of these providers.')
      // it was about that provider: picking another clears it
      await q('own-provider-kind').setValue('google-vertex')
      expect(wrapper.text()).not.toContain('Pick one of these providers.')
    })

    it('Remove says what happens to an account, not that turns are refused for an address', async () => {
      await open(async () => ({ provider: VERTEX, builtin_providers: BUILTIN }))
      await flushPromises()
      await q('own-provider-remove').trigger('click')
      await flushPromises()
      expect(document.body.textContent).toContain('no longer use these values')
      expect(document.body.textContent).toContain("the container's own value")
      expect(document.body.textContent).toContain("only the agent's .env has a value, they are refused")
      expect(document.body.textContent).not.toContain('are refused until a provider is set again')
    })
  })
})
