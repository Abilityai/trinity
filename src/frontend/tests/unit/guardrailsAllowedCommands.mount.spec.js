// @vitest-environment jsdom
/**
 * Settings › Guardrails shows "Commands for everyone" only where the owner can
 * allow commands (trinity-enterprise#1637), MOUNTED.
 *
 * The section is offered by an entitlement. Without it the pane renders no
 * part of it and asks the backend nothing about it; the system agent never
 * gets it. With it, the section is handed the agent and its runtime.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const store = vi.hoisted(() => ({
  getGuardrails: vi.fn(), setGuardrails: vi.fn(), getAllowedCommands: vi.fn(), setAllowedCommands: vi.fn(),
}))
vi.mock('../../src/stores/agents', () => ({ useAgentsStore: () => store }))

import GuardrailsPane from '../../src/components/agent-settings/GuardrailsPane.vue'
import AllowedCommandsSection from '../../src/components/agent-settings/AllowedCommandsSection.vue'
import { useEnterpriseStore } from '../../src/stores/enterprise'

let wrapper
beforeEach(() => {
  setActivePinia(createPinia())
  vi.clearAllMocks()
  store.getGuardrails.mockResolvedValue({ guardrails: {} })
  store.getAllowedCommands.mockResolvedValue({ entries: [], running: true, applied: true, supported: true })
})
afterEach(() => wrapper?.unmount())

async function mountPane(features, props = {}) {
  useEnterpriseStore().enterpriseFeatures = features
  wrapper = mount(GuardrailsPane, {
    props: { agentName: 'scout', runtime: 'claude-code', ...props },
    global: {
      stubs: {
        ToolAccessSection: true, SelfChangePermissionsPanel: true, CrossModelValidationPanel: true,
        ReliabilityPanel: true, RetrievalMemoryToggle: true, RetrievalMemorySearch: true,
        PersonMemorySection: true, GuardrailEventsSection: true,
      },
    },
  })
  await flushPromises()
}

describe('Commands for everyone in the Guardrails pane', () => {
  it('is shown where the owner can allow commands, with the agent and its runtime', async () => {
    await mountPane(['allowed_commands'], { runtime: 'codex' })
    const section = wrapper.findComponent(AllowedCommandsSection)
    expect(section.exists()).toBe(true)
    expect(section.props()).toMatchObject({ agentName: 'scout', runtime: 'codex' })
    expect(store.getAllowedCommands).toHaveBeenCalledWith('scout')
    expect(wrapper.text()).toContain('Commands for everyone')
  })

  it('is absent without the entitlement, and nothing is asked', async () => {
    await mountPane(['cross_model_validation'])
    expect(wrapper.findComponent(AllowedCommandsSection).exists()).toBe(false)
    expect(wrapper.text()).not.toContain('Commands for everyone')
    expect(store.getAllowedCommands).not.toHaveBeenCalled()
  })

  it('is absent on the system agent', async () => {
    await mountPane(['allowed_commands'], { isSystem: true })
    expect(wrapper.findComponent(AllowedCommandsSection).exists()).toBe(false)
    expect(store.getAllowedCommands).not.toHaveBeenCalled()
  })

  it('sits after Bounds and before Unprompted work', async () => {
    await mountPane(['allowed_commands'])
    const titles = wrapper.findAll('h3').map((h) => h.text())
    expect(titles.indexOf('Commands for everyone')).toBe(titles.indexOf('Bounds') + 1)
    expect(titles.indexOf('Unprompted work')).toBe(titles.indexOf('Commands for everyone') + 1)
  })
})
