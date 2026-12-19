// @vitest-environment jsdom
/**
 * Settings › Guardrails says when the turn limits are not enforced
 * (abilityai/trinity-enterprise#1512), MOUNTED.
 *
 * Gemini CLI and Codex have no turn cap. The rules summary shows "Max turns:
 * chat … · task …" for every agent, which on those runtimes reads as a limit
 * that holds. GET /guardrails carries `run_limits.turn_limit_enforced` and a
 * `note` naming the runtime; the pane shows that note, and nothing on a
 * runtime that enforces the limit.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const store = vi.hoisted(() => ({ getGuardrails: vi.fn(), setGuardrails: vi.fn() }))
vi.mock('../../src/stores/agents', () => ({ useAgentsStore: () => store }))

import GuardrailsPane from '../../src/components/agent-settings/GuardrailsPane.vue'

const NOTE = 'This agent runs on Gemini CLI, which has no turn limit: turns for a task and ' +
  'turns for a chat are stored but not enforced. The time limit applies.'

let wrapper
beforeEach(() => {
  setActivePinia(createPinia())
  vi.clearAllMocks()
})
afterEach(() => wrapper?.unmount())

async function mountWith(runLimits) {
  store.getGuardrails.mockResolvedValue({ guardrails: { max_turns_task: 300 }, run_limits: runLimits })
  wrapper = mount(GuardrailsPane, {
    props: { agentName: 'scout' },
    global: {
      stubs: {
        ToolAccessSection: true, SelfChangePermissionsPanel: true, CrossModelValidationPanel: true,
        ReliabilityPanel: true, RetrievalMemoryToggle: true, RetrievalMemorySearch: true,
        GuardrailEventsSection: true,
      },
    },
  })
  await flushPromises()
}

const NOTE_SEL = '[data-testid="guardrails-turn-limit-note"]'

describe('the turn-limit note', () => {
  it('names the runtime when it has no turn cap', async () => {
    await mountWith({ runtime: 'gemini-cli', turn_limit_enforced: false, note: NOTE })
    expect(wrapper.find(NOTE_SEL).exists()).toBe(true)
    expect(wrapper.find(NOTE_SEL).text()).toBe(NOTE)
  })

  it('is absent where the runtime enforces the limit', async () => {
    await mountWith({ runtime: 'claude-code', turn_limit_enforced: true, note: null })
    expect(wrapper.find(NOTE_SEL).exists()).toBe(false)
  })

  it('is absent when the read carries no run_limits (an older backend)', async () => {
    await mountWith(undefined)
    expect(wrapper.find(NOTE_SEL).exists()).toBe(false)
  })
})
