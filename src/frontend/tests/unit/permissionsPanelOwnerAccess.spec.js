// @vitest-environment jsdom
/**
 * trinity#4577 — the Permissions tab says when a permission would have no effect.
 *
 * An edge S -> T only works while S's owner can open T. The read gives each row
 * `owner_has_access` (for an owner or an admin); a row whose owner cannot open
 * the target is disabled with the reason when it is not granted, and flagged
 * when it is (it can still be removed). Allow All skips the disabled rows; a
 * row unticked and saved becomes disabled; a failed save keeps it re-tickable.
 * A row without the field (an older backend) renders as before.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import PermissionsPanel from '../../src/components/PermissionsPanel.vue'
import { useAgentsStore } from '../../src/stores/agents'

const NOT_GRANTED = "No effect: this agent's owner can't open {t}. Share {t} with them first."
const GRANTED = "Granted, but has no effect: this agent's owner can't open {t}. Share it with them, or remove this permission. A shared folder already mounted from {t} stays until this agent restarts."

async function mountPanel(rows, { save } = {}) {
  setActivePinia(createPinia())
  const agents = useAgentsStore()
  vi.spyOn(agents, 'getAgentPermissions').mockResolvedValue({ available_agents: rows })
  const setter = vi.spyOn(agents, 'setAgentPermissions').mockImplementation(save || (async () => ({})))
  vi.spyOn(agents, 'getAgentPeerSkills').mockResolvedValue({ caller: 'source', targets: [] })
  vi.spyOn(agents, 'getAgentPeerSkillEnforcement').mockResolvedValue({ reachable: false, hook: null })
  const wrapper = mount(PermissionsPanel, { props: { agentName: 'source', agentStatus: 'running' } })
  await flushPromises()
  return { wrapper, setter }
}

const box = (wrapper, name) => wrapper.find(`#perm-${name}`)
const note = (wrapper, name) => wrapper.find(`[data-testid="permission-owner-access-${name}"]`)
const save = async (wrapper) => {
  const button = wrapper.findAll('button').find(b => b.text().includes('Save Permissions'))
  await button.trigger('click')
  await flushPromises()
}

describe('PermissionsPanel — permissions the owner cannot use (mounted)', () => {
  beforeEach(() => { vi.restoreAllMocks() })

  it('disables a row the owner cannot open and says why', async () => {
    const { wrapper } = await mountPanel([
      { name: 'theirs', status: 'running', permitted: false, owner_has_access: false },
      { name: 'mine', status: 'running', permitted: false, owner_has_access: true },
    ])
    expect(box(wrapper, 'theirs').element.disabled).toBe(true)
    expect(note(wrapper, 'theirs').text()).toBe(NOT_GRANTED.replaceAll('{t}', 'theirs'))
    expect(box(wrapper, 'theirs').attributes('aria-describedby')).toBe(note(wrapper, 'theirs').attributes('id'))
    expect(box(wrapper, 'mine').element.disabled).toBe(false)
    expect(note(wrapper, 'mine').exists()).toBe(false)
  })

  it('flags a granted row that has no effect, and lets it be unticked and re-ticked before a save', async () => {
    const { wrapper } = await mountPanel([
      { name: 'theirs', status: 'running', permitted: true, owner_has_access: false },
    ])
    expect(note(wrapper, 'theirs').text()).toBe(GRANTED.replaceAll('{t}', 'theirs'))
    expect(box(wrapper, 'theirs').element.disabled).toBe(false)
    await box(wrapper, 'theirs').setValue(false)
    expect(box(wrapper, 'theirs').element.disabled).toBe(false)
    await box(wrapper, 'theirs').setValue(true)
    expect(box(wrapper, 'theirs').element.checked).toBe(true)
  })

  it('a granted row unticked and saved is then disabled', async () => {
    const { wrapper, setter } = await mountPanel([
      { name: 'theirs', status: 'running', permitted: true, owner_has_access: false },
      { name: 'mine', status: 'running', permitted: true, owner_has_access: true },
    ])
    await box(wrapper, 'theirs').setValue(false)
    await save(wrapper)
    expect(setter).toHaveBeenCalledWith('source', ['mine'])
    expect(box(wrapper, 'theirs').element.disabled).toBe(true)
    expect(note(wrapper, 'theirs').text()).toBe(NOT_GRANTED.replaceAll('{t}', 'theirs'))
  })

  it('a failed save keeps the unticked row re-tickable', async () => {
    const { wrapper } = await mountPanel([
      { name: 'theirs', status: 'running', permitted: true, owner_has_access: false },
    ], { save: async () => { throw Object.assign(new Error('no'), { response: { data: { detail: 'nope' } } }) } })
    await box(wrapper, 'theirs').setValue(false)
    await save(wrapper)
    expect(wrapper.text()).toContain('nope')
    expect(box(wrapper, 'theirs').element.disabled).toBe(false)
  })

  it('Allow All leaves out the rows that cannot be granted; Allow None clears every row', async () => {
    const { wrapper, setter } = await mountPanel([
      { name: 'theirs', status: 'running', permitted: false, owner_has_access: false },
      { name: 'stale', status: 'running', permitted: true, owner_has_access: false },
      { name: 'mine', status: 'running', permitted: false, owner_has_access: true },
    ])
    const button = label => wrapper.findAll('button').find(b => b.text() === label)
    await button('Allow All').trigger('click')
    await save(wrapper)
    expect(setter).toHaveBeenLastCalledWith('source', ['stale', 'mine'])
    await button('Allow None').trigger('click')
    expect(box(wrapper, 'stale').element.checked).toBe(false)
    await save(wrapper)
    expect(setter).toHaveBeenLastCalledWith('source', [])
  })

  it('a row without the field renders as before', async () => {
    const { wrapper } = await mountPanel([
      { name: 'peer', status: 'running', permitted: false },
    ])
    expect(box(wrapper, 'peer').element.disabled).toBe(false)
    expect(wrapper.find('[data-testid^="permission-owner-access-"]').exists()).toBe(false)
  })
})
