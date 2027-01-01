// @vitest-environment jsdom
/**
 * The visitor switch tells the owner of an OpenCode agent that it has no
 * effect there (abilityai/trinity-enterprise#1818), MOUNTED.
 *
 * An OpenCode agent refuses every channel and public-link visitor's message
 * whatever `visitor_shell` says (abilityai/trinity-enterprise#1382): its guard
 * bridge runs the guardrail hooks but not the fence that holds a turn's file
 * tools to a visitor's paths. The switch still saves as before; its
 * description gains one sentence on OpenCode, and on every other runtime it
 * renders exactly as it did. The runtime reaches the panel from the
 * Guardrails pane, so the pane is mounted too.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const store = vi.hoisted(() => ({ getGuardrails: vi.fn(), setGuardrails: vi.fn() }))
vi.mock('../../src/stores/agents', () => ({ useAgentsStore: () => store }))

import GuardrailsPanel from '../../src/components/GuardrailsPanel.vue'
import GuardrailsPane from '../../src/components/agent-settings/GuardrailsPane.vue'
import BaseToggle from '../../src/components/base/BaseToggle.vue'

const SENTENCE = "This agent runs on OpenCode, which cannot hold a visitor's conversation to what a " +
  "visitor may use, so it refuses every channel and public-link visitor's message whatever " +
  'this switch says. Switch the agent to Claude Code to take these conversations.'

const SWITCH = '[data-testid="guardrails-visitor-shell"]'
const HINT = `${SWITCH} p`

let wrapper
beforeEach(() => {
  setActivePinia(createPinia())
  vi.clearAllMocks()
  store.getGuardrails.mockResolvedValue({ guardrails: {} })
  store.setGuardrails.mockResolvedValue({})
})
afterEach(() => wrapper?.unmount())

async function mountPanel(props = {}) {
  wrapper = mount(GuardrailsPanel, { props: { agentName: 'atlas', embedded: true, ...props } })
  await flushPromises()
  return wrapper
}

describe('the visitor switch on an OpenCode agent', () => {
  it('ends its description with the sentence that it has no effect there', async () => {
    await mountPanel({ runtime: 'opencode' })
    const hint = wrapper.find(HINT).text()
    expect(hint.endsWith(`Applies to the next message. ${SENTENCE}`)).toBe(true)
    expect(hint.split(SENTENCE)).toHaveLength(2)
  })

  it('reads the runtime the way the page writes it, in any case', async () => {
    await mountPanel({ runtime: 'OpenCode' })
    expect(wrapper.find(HINT).text()).toContain(SENTENCE)
  })

  it('still works: it saves the key and is neither hidden nor disabled', async () => {
    await mountPanel({ runtime: 'opencode' })
    const toggle = wrapper.find(SWITCH).findComponent(BaseToggle)
    expect(toggle.exists()).toBe(true)
    expect(toggle.props('disabled')).toBe(false)
    toggle.vm.$emit('update:modelValue', true)
    await flushPromises()
    expect(store.setGuardrails).toHaveBeenCalledWith('atlas', { visitor_shell: true })
  })
})

describe('the visitor switch on every other runtime', () => {
  it.each(['claude-code', 'codex', 'gemini-cli'])('renders exactly as with no runtime given: %s', async (runtime) => {
    const before = (await mountPanel()).find(SWITCH).html()
    wrapper.unmount()
    const shown = (await mountPanel({ runtime })).find(SWITCH)
    expect(shown.text()).not.toContain('OpenCode')
    expect(shown.find('p').text().endsWith('Applies to the next message.')).toBe(true)
    expect(shown.html()).toBe(before)
  })
})

describe('the Guardrails pane', () => {
  async function openRules(runtime) {
    wrapper = mount(GuardrailsPane, {
      props: { agentName: 'atlas', runtime },
      global: {
        stubs: {
          ToolAccessSection: true, SelfChangePermissionsPanel: true, CrossModelValidationPanel: true,
          ReliabilityPanel: true, RetrievalMemoryToggle: true, RetrievalMemorySearch: true,
          PersonMemorySection: true, GuardrailEventsSection: true,
        },
      },
    })
    await flushPromises()
    const manage = wrapper.findAll('button').find((b) => b.text() === 'Manage rules')
    await manage.trigger('click')
    await flushPromises()
  }

  it("hands the agent's runtime to the rules editor, so the sentence shows on OpenCode", async () => {
    await openRules('opencode')
    expect(wrapper.findComponent(GuardrailsPanel).props('runtime')).toBe('opencode')
    expect(wrapper.find(HINT).text()).toContain(SENTENCE)
  })

  it('shows no sentence on Claude Code', async () => {
    await openRules('claude-code')
    expect(wrapper.find(HINT).text()).not.toContain('OpenCode')
  })
})
