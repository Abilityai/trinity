// @vitest-environment jsdom
/**
 * trinity-enterprise#1388 — first-run setup finishes on any one working model
 * source. Mounted against a stubbed client: what the step sends, what it does
 * with a refusal, when the step counts as done, and what the agent step says.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() }))
vi.mock('@/api', () => ({ default: api }))
// stores/sessions.js reads the flags through axios itself.
vi.mock('axios', () => ({ default: api }))
vi.mock('vue-router', () => ({
  useRoute: () => ({ path: '/', params: {}, query: {} }),
  useRouter: () => ({ push: async () => {}, replace: async () => {} }),
}))

import FirstRunOverlay from '@/components/onboarding/FirstRunOverlay.vue'
import StepAgent from '@/components/onboarding/steps/StepAgent.vue'
import StepClaude from '@/components/onboarding/steps/StepClaude.vue'
import { FIRST_RUN_STEPS, canContinue, isFirstRunOverlayVisible } from '@/components/onboarding/firstRunSteps'
import { useAssistantStore } from '@/stores/assistant'
import { useAuthStore } from '@/stores/auth'
import { useFirstRunStore } from '@/stores/firstRun'
import { useSessionsStore } from '@/stores/sessions'

const KEY = 'sk-or-v1-not-a-real-key'
const SAVED = {
  success: true, model: 'openrouter/anthropic/claude-sonnet-5', default_runtime: 'opencode',
  default_runtime_changed: true, model_source: 'openrouter',
}
const at = (id) => `[data-testid="${id}"]`
const refuse = (field, message) =>
  Promise.reject({ response: { status: 400, data: { detail: { code: 'model_source_refused', field, message } } } })

let wrapper
beforeEach(() => {
  // OverflowTabs measures itself; jsdom has no ResizeObserver.
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  localStorage.clear()
  setActivePinia(createPinia())
  for (const fn of Object.values(api)) fn.mockReset().mockResolvedValue({ data: {} })
})
afterEach(() => {
  wrapper?.unmount()
  vi.unstubAllGlobals()
})

async function openTab(label, ctx = {}) {
  wrapper = mount(StepClaude, { props: { ctx }, attachTo: document.body })
  await flushPromises()
  if (label) {
    // jsdom has no widths, so a tab may sit in the strip or its counted menu.
    const tab = wrapper.findAll('button').find((b) => b.text().trim() === label)
    expect(tab, `tab ${label}`).toBeTruthy()
    await tab.trigger('click')
  }
  return wrapper
}

const type = (id, value) => wrapper.find(`input${at(id)}, ${at(id)} input`).setValue(value)
const submit = async (source) => {
  await wrapper.find(at(`first-run-source-${source}`)).trigger('submit')
  await flushPromises()
}

describe('the model step', () => {
  it('opens on the Claude subscription tab, with nothing sent', async () => {
    await openTab()
    expect(wrapper.find(at('first-run-claude-connect')).exists()).toBe(true)
    expect(wrapper.find(at('first-run-source-connect')).exists()).toBe(false)
    expect(api.put).not.toHaveBeenCalled()
  })

  it('connects OpenRouter with the pre-filled model, then completes', async () => {
    await openTab('OpenRouter')
    api.put.mockResolvedValueOnce({ data: SAVED })
    await type('first-run-source-key', ` ${KEY} `)
    await submit('openrouter')

    expect(api.put).toHaveBeenCalledTimes(1)
    expect(api.put).toHaveBeenCalledWith('/api/settings/model-source', {
      source: 'openrouter', model: 'anthropic/claude-sonnet-5', api_key: KEY,
    })
    expect(wrapper.emitted('complete')).toHaveLength(1)
    const line = wrapper.find(at('first-run-claude-connected')).text()
    expect(line).toContain('New agents run on OpenCode with openrouter/anthropic/claude-sonnet-5')
    expect(line).toContain('stay idle unless you also connect Claude')
    expect(line).not.toContain('already on OpenCode')
    expect(wrapper.html()).not.toContain(KEY)
  })

  it('tells the admin about the agents already on OpenCode after a save', async () => {
    await openTab('OpenRouter')
    api.put.mockResolvedValueOnce({ data: { ...SAVED, opencode_agents: 2 } })
    await type('first-run-source-key', KEY)
    await submit('openrouter')

    const line = wrapper.find(at('first-run-claude-connected')).text()
    expect(line).toContain('default for the 2 agents already on OpenCode. Restart them so the new key or address reaches them.')
  })

  it('connects a local model by address, and sends no key', async () => {
    await openTab('Local model')
    api.put.mockResolvedValueOnce({ data: { ...SAVED, model: 'ollama/qwen3.6:27b', model_source: 'local' } })
    await type('first-run-source-url', 'http://192.168.1.20:11434')
    await submit('local')
    expect(api.put, 'no model named yet').not.toHaveBeenCalled()

    await type('first-run-source-model', 'qwen3.6:27b')
    await submit('local')
    expect(api.put).toHaveBeenCalledWith('/api/settings/model-source', {
      source: 'local', model: 'qwen3.6:27b', base_url: 'http://192.168.1.20:11434',
    })
    expect(wrapper.emitted('complete')).toHaveLength(1)
  })

  it('puts a refusal under the field it is about, and does not complete', async () => {
    await openTab('OpenRouter')
    api.put.mockReturnValueOnce(refuse('model', "OpenRouter has no model 'x/y'."))
    await type('first-run-source-key', KEY)
    await type('first-run-source-model', 'x/y')
    await submit('openrouter')

    expect(wrapper.text()).toContain("OpenRouter has no model 'x/y'.")
    expect(wrapper.emitted('complete')).toBeUndefined()
    expect(wrapper.find(at('first-run-claude-connected')).exists()).toBe(false)

    await type('first-run-source-model', 'x/z')
    expect(wrapper.text()).not.toContain("OpenRouter has no model 'x/y'.")
  })

  it('shows a failure that belongs to no field, and does not complete', async () => {
    await openTab('OpenRouter')
    api.put.mockRejectedValueOnce(new Error('Network Error'))
    await type('first-run-source-key', KEY)
    await submit('openrouter')
    expect(wrapper.find('[role="alert"]').exists()).toBe(true)
    expect(wrapper.emitted('complete')).toBeUndefined()
  })

  it('never says seeded agents are idle where Claude is connected', async () => {
    await openTab('OpenRouter', { claudeAuthConfigured: true, modelSource: 'claude' })
    api.put.mockResolvedValueOnce({
      data: { ...SAVED, default_runtime: 'claude-code', default_runtime_changed: false, model_source: 'claude' },
    })
    await type('first-run-source-key', KEY)
    await submit('openrouter')
    const line = wrapper.find(at('first-run-claude-connected')).text()
    expect(line).toContain('New agents keep running on Claude Code')
    expect(line).not.toContain('idle')
  })

  it('says only what changed where Claude is connected and OpenCode is already the default', async () => {
    await openTab('OpenRouter', { claudeAuthConfigured: true, modelSource: 'claude' })
    api.put.mockResolvedValueOnce({ data: { ...SAVED, default_runtime_changed: false, model_source: 'claude' } })
    await type('first-run-source-key', KEY)
    await submit('openrouter')
    const line = wrapper.find(at('first-run-claude-connected')).text()
    expect(line).toContain('New agents run on OpenCode')
    expect(line).not.toContain('idle')
  })
})

describe('when the required step is done', () => {
  const step = FIRST_RUN_STEPS.find((s) => s.required)
  const admin = { isAdmin: true, flagsLoaded: true, profileVerified: true, firstRunLoaded: true, hasEmail: true, telemetryDismissed: true }

  it.each([
    [{}, true],
    [{ claudeAuthConfigured: true }, false],           // an older backend names no source
    [{ claudeAuthConfigured: false, modelSource: 'openrouter' }, false],
    [{ claudeAuthConfigured: false, modelSource: 'local' }, false],
    [{ claudeAuthConfigured: false, modelSource: 'included' }, false], // trinity-enterprise#1350
    [{ claudeAuthConfigured: false, modelSource: null }, true],
  ])('%o → still to do: %s', (source, pending) => {
    const ctx = { ...admin, ...source }
    expect(step.applies(ctx)).toBe(pending)
    expect(canContinue({ step, ctx })).toBe(!pending)
    expect(isFirstRunOverlayVisible(ctx)).toBe(pending)
  })
})

describe('"Finish later" warns about idle agents only with no source', () => {
  async function consequence(modelSource) {
    api.get.mockImplementation(async (url) => (
      url === '/api/settings/feature-flags'
        ? { data: { claude_auth_configured: false, model_source: modelSource } }
        : { data: {} }
    ))
    const sessions = useSessionsStore()
    await sessions.loadFeatureFlags(true)
    useAuthStore().$patch({ profileVerified: true, user: { role: 'admin', email: 'admin@example.com' } })
    const firstRun = useFirstRunStore()
    firstRun.loaded = true
    firstRun.firstRun = true
    useAssistantStore().corner = 'help'
    wrapper = mount(FirstRunOverlay, { attachTo: document.body })
    await flushPromises()
    if (modelSource) {
      // Setup is open for the first agent; the model step is not in it.
      expect(document.body.textContent).not.toContain('Connect a model')
    }
    document.querySelector(at('first-run-finish-later-footer')).click()
    await flushPromises()
    return document.querySelector(at('confirm-dialog-content')).textContent
  }

  it('warns when nothing is connected', async () => {
    const message = await consequence(null)
    expect(message).toContain('Your agents stay idle until you connect a model')
    // An OpenRouter key or a local address saved there does not finish setup.
    expect(message).not.toContain('Settings → Integrations')
    expect(message).toContain('Settings → General → Re-run setup')
  })
  it('does not when OpenRouter is', async () => {
    const message = await consequence('openrouter')
    expect(message).toContain('Re-run setup')
    expect(message).not.toContain('idle')
  })
})

describe('the agent step', () => {
  async function agentStep(ctx, runtimes) {
    api.get.mockImplementation(async (url) => (url === '/api/agents/runtimes' ? { data: runtimes } : { data: {} }))
    wrapper = mount(StepAgent, {
      props: { ctx: { firstRun: true, demoAgent: 'cornelius', ...ctx } },
      global: { stubs: { CreateAgentModal: true } },
    })
    await flushPromises()
    return wrapper
  }
  const claude = { id: 'claude-code', label: 'Claude Code' }
  const opencode = { id: 'opencode', label: 'OpenCode', model: 'openrouter/anthropic/claude-sonnet-5' }

  it('says which runtime and model the first agent gets, and hides the seeded agent that cannot run', async () => {
    await agentStep({ claudeAuthConfigured: false, modelSource: 'openrouter' }, { runtimes: [claude, opencode], default: 'opencode' })
    expect(wrapper.find(at('first-run-agent-runtime')).text())
      .toBe('It will run on OpenCode with openrouter/anthropic/claude-sonnet-5.')
    expect(wrapper.find(at('first-run-show-me')).exists()).toBe(false)
  })

  it('with Claude, names Claude Code and still offers the seeded agent', async () => {
    await agentStep({ claudeAuthConfigured: true, modelSource: 'claude' }, { runtimes: [claude, opencode], default: 'claude-code' })
    expect(wrapper.find(at('first-run-agent-runtime')).text()).toBe('It will run on Claude Code.')
    expect(wrapper.find(at('first-run-show-me')).exists()).toBe(true)
  })

  it('names no runtime when the read failed', async () => {
    api.get.mockRejectedValue(new Error('down'))
    wrapper = mount(StepAgent, { props: { ctx: { firstRun: true } }, global: { stubs: { CreateAgentModal: true } } })
    await flushPromises()
    expect(wrapper.find(at('first-run-agent-runtime')).text()).toBe('')
  })
})

// trinity-enterprise#1350: new agents run on the models included with the
// instance, so setup says so instead of asking for a source.
describe('an instance whose new agents run on the included models', () => {
  it('says what new agents run on', async () => {
    await openTab(null, { claudeAuthConfigured: false, modelSource: 'included' })
    const line = wrapper.find(at('first-run-claude-connected')).text()
    expect(line).toContain('New agents run on the models included with this instance')
    expect(line).not.toContain('idle')
  })
})
