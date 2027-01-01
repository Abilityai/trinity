// @vitest-environment jsdom
/**
 * trinity-enterprise#1318, #1622: the owner's switch for people seated on the agent.
 *
 * A person seated as primary, approver or collaborator has the agent work in
 * full for them (commands, its own playbooks and tools, a Gemini or Codex
 * turn); a viewer does not. The owner can turn that off per agent, below the
 * visitor switch; default on. The stored key kept its first name. People are seated by an
 * optional module, so without it the switch is not shown. `primary_reach` lives
 * in the same guardrails object the save replaces, so the toggle saves exactly
 * what is stored plus its own key, and every other save in the panel carries it
 * along. Mounted, not grepped (#2918): the switch gates a security-relevant write.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

const getGuardrails = vi.fn()
const setGuardrails = vi.fn()
const loadFeatureFlags = vi.fn().mockResolvedValue(undefined)
const entitled = { value: true }

vi.mock('../../src/stores/agents', () => ({
  useAgentsStore: () => ({ getGuardrails, setGuardrails }),
}))
vi.mock('../../src/stores/enterprise', () => ({
  useEnterpriseStore: () => ({
    isEntitled: (feature) => entitled.value && feature === 'assignments',
    loadFeatureFlags,
  }),
}))

// eslint-disable-next-line import/first
import GuardrailsPanel from '../../src/components/GuardrailsPanel.vue'
// eslint-disable-next-line import/first
import BaseToggle from '../../src/components/base/BaseToggle.vue'

async function open(guardrails) {
  getGuardrails.mockResolvedValue({ guardrails })
  const notify = vi.fn()
  const w = mount(GuardrailsPanel, { props: { agentName: 'finance', notify } })
  await flushPromises()
  const section = () => w.find('[data-testid="guardrails-seat-reach"]')
  const toggle = () => section().findComponent(BaseToggle)
  const visitor = () => w.find('[data-testid="guardrails-visitor-shell"]').findComponent(BaseToggle)
  return { w, notify, section, toggle, visitor }
}

beforeEach(() => {
  getGuardrails.mockReset()
  setGuardrails.mockReset()
  loadFeatureFlags.mockClear()
  entitled.value = true
})

describe('the seat reach switch (ent#1318)', () => {
  it('is not shown where people cannot be seated on agents', async () => {
    entitled.value = false
    const { section, w } = await open({})
    expect(section().exists()).toBe(false)
    expect(w.text()).not.toContain('Seated people')
    expect(w.text()).not.toContain('seated on it')
  })

  it('asks which modules the instance has', async () => {
    await open({})
    expect(loadFeatureFlags).toHaveBeenCalled()
  })

  it('names who it is for: the three seats that get it, and the one that does not', async () => {
    const { toggle, section, visitor, w } = await open({})
    expect(toggle().props('label')).toBe('Seated people get the agent in full')
    expect(section().find('[aria-label="Seated people get the agent in full"]').exists()).toBe(true)
    const text = section().text()
    expect(text).toContain('people seated on this agent as primary, approver or collaborator')
    expect(text).toContain('A viewer seat gives none of this')
    expect(visitor().exists()).toBe(true)
    expect(w.find('[data-testid="guardrails-visitor-shell"]').text())
      .toContain('never run commands, except people seated on it (below)')
    expect(w.text()).not.toContain('primary person')
  })

  it('reads absent as on, and says what on does and does not give', async () => {
    const { toggle, section } = await open({})
    expect(toggle().props('modelValue')).toBe(true)
    const text = section().text()
    expect(text).toContain('run commands')
    expect(text).toContain('still cannot use Trinity to change its settings')
    expect(text).toContain('its own files, which it can also edit')
    expect(text).toContain('or to set up loops and reminders.')
    expect(text).toContain('It can set up a schedule for them on this agent; the schedule is theirs and ends with the seat.')
    expect(text).not.toContain('set up schedules')
    expect(text).toContain('you trust these people with what the agent can reach')
  })

  it('names every runtime the agent works in full on', async () => {
    const { section } = await open({})
    expect(section().text().replace(/\s+/g, ' '))
      .toContain('the tools you added, also on a Gemini, Codex or OpenCode agent and when another agent calls it')
  })

  it('says what off gives them, on a runtime that refuses their messages too', async () => {
    const { section } = await open({})
    const text = section().text().replace(/\s+/g, ' ')
    expect(text).toContain('Off: they get what anyone else you share the agent with gets: answers, with no commands ' +
      'but those you allow for everyone. A Gemini, Codex or OpenCode agent refuses their messages.')
    expect(text).not.toContain('they get answers without running commands')
  })

  it('says, in its own paragraph and no warning colour, what a user key in the environment gives (trinity-enterprise#1621)', async () => {
    const { section } = await open({})
    const KEY = "A Trinity user key in an agent's environment gives every seated person with reach that " +
      "key's role on the whole instance; keep only the agent's own key there."
    const paragraphs = section().findAll('p')
    expect(paragraphs.length).toBe(2)
    expect(paragraphs[1].text()).toBe(KEY)
    expect(paragraphs[1].classes()).toEqual(paragraphs[0].classes())
    expect(paragraphs[1].classes().join(' ')).not.toMatch(/warn|danger|red|amber|yellow|orange/)
  })

  it('reads a stored false as off', async () => {
    const { toggle } = await open({ primary_reach: false })
    expect(toggle().props('modelValue')).toBe(false)
  })

  it('says so when it is turned back on', async () => {
    setGuardrails.mockResolvedValue({})
    const { toggle, notify } = await open({ primary_reach: false })
    toggle().vm.$emit('update:modelValue', true)
    await flushPromises()
    expect(setGuardrails).toHaveBeenCalledWith('finance', { primary_reach: true })
    expect(notify).toHaveBeenCalledWith('Seated people get the agent in full again', 'success')
  })

  it('saves what is stored plus its key, never an unsaved field edit', async () => {
    setGuardrails.mockResolvedValue({})
    const { w, toggle, notify } = await open({ max_turns_chat: 10, visitor_shell: false })
    await w.find('#gr-max-turns-chat').setValue(99)
    toggle().vm.$emit('update:modelValue', false)
    await flushPromises()
    expect(setGuardrails).toHaveBeenCalledWith('finance', {
      max_turns_chat: 10, visitor_shell: false, primary_reach: false,
    })
    expect(toggle().props('modelValue')).toBe(false)
    expect(notify).toHaveBeenCalledWith('Seated people can no longer have the agent run commands', 'success')
  })

  // Only the switch itself sends the key. Every other save leaves it out and
  // the backend keeps what is stored, so a tab opened before the owner turned
  // it off elsewhere cannot write the older value back.
  it('the visitor switch leaves it out', async () => {
    setGuardrails.mockResolvedValue({})
    const { toggle, visitor } = await open({ primary_reach: true })
    toggle().vm.$emit('update:modelValue', false)
    await flushPromises()
    visitor().vm.$emit('update:modelValue', false)
    await flushPromises()
    expect(setGuardrails).toHaveBeenLastCalledWith('finance', { visitor_shell: false })
  })

  it.each([true, false])('a save of the turn limits leaves a stored %s out', async (stored) => {
    setGuardrails.mockResolvedValue({})
    const { w } = await open({ primary_reach: stored, max_turns_chat: 10 })
    await w.find('#gr-max-turns-chat').setValue(20)
    await w.find('form').trigger('submit')
    await flushPromises()
    expect(setGuardrails).toHaveBeenCalledWith('finance', { max_turns_chat: 20 })
  })

  it('a save of the turn limits right after switching it off leaves it out too', async () => {
    setGuardrails.mockResolvedValue({})
    const { w, toggle } = await open({})
    toggle().vm.$emit('update:modelValue', false)
    await flushPromises()
    await w.find('#gr-max-turns-chat').setValue(20)
    await w.find('form').trigger('submit')
    await flushPromises()
    expect(setGuardrails).toHaveBeenLastCalledWith('finance', { max_turns_chat: 20 })
  })

  it('a failed save puts the switch back and says why', async () => {
    setGuardrails.mockRejectedValue({ response: { data: { detail: 'primary_reach must be true or false' } } })
    const { w, toggle, notify } = await open({})
    toggle().vm.$emit('update:modelValue', false)
    await flushPromises()
    expect(toggle().props('modelValue')).toBe(true)
    expect(w.text()).toContain('primary_reach must be true or false')
    expect(notify).toHaveBeenCalledWith('primary_reach must be true or false', 'error')
  })
})
