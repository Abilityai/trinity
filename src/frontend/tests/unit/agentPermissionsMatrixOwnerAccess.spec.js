// @vitest-environment jsdom
/**
 * trinity-enterprise#1523 — the permissions matrix says when a grant has no effect.
 *
 * An edge S -> T only works while S's owner can open T (trinity#4577). For a
 * row the caller may manage, the matrix read gives each edge
 * `owner_has_access` and the row `owner_cannot_open`. A granted pair with no
 * effect is marked in words; a pair that cannot be granted keeps its reason
 * in the rail with Grant disabled; Grant all and Copy grants skip those pairs
 * and say how many; Revoke and Revoke all are never held back. Owner data is
 * re-read after every write and when the page is looked at again. A response without the fields (an older backend,
 * or a row the caller may not manage) renders as before.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import AgentPermissionsMatrix from '../../src/components/AgentPermissionsMatrix.vue'
import { useAgentsStore } from '../../src/stores/agents'

const GRANTED = "Granted, but has no effect: {s}'s owner can't open {t}. Share {t} with them, or revoke this permission. A shared folder already mounted from {t} stays until {s} restarts."
const NOT_GRANTED = "No effect: {s}'s owner can't open {t}. Share {t} with them first."
const fill = (text, s, t) => text.replaceAll('{s}', s).replaceAll('{t}', t)

// carol's agents: carol-a and carol-b. admin-x is admin's, which carol can't open.
const AT = '2026-12-05T00:00:00Z'
const edge = (source, target, extra = {}) => ({ source, target, granted_by: 'admin', granted_at: AT, ...extra })

function marked() {
  return {
    agents: [
      { name: 'admin-x', is_owner: true, owner_cannot_open: [] },
      { name: 'carol-a', is_owner: false, owner_cannot_open: ['admin-x'] },
      { name: 'carol-b', is_owner: false, owner_cannot_open: ['admin-x'] },
    ],
    edges: [
      edge('carol-a', 'admin-x', { owner_has_access: false }),
      edge('carol-a', 'carol-b', { owner_has_access: true }),
    ],
  }
}

function plain() {
  return {
    agents: [{ name: 'admin-x', is_owner: true }, { name: 'carol-a', is_owner: false }, { name: 'carol-b', is_owner: false }],
    edges: [edge('carol-a', 'admin-x'), edge('carol-a', 'carol-b')],
  }
}

async function mountMatrix(...responses) {
  setActivePinia(createPinia())
  const store = useAgentsStore()
  const read = vi.spyOn(store, 'getPermissionsMatrix')
  for (const r of responses) read.mockResolvedValueOnce(r)
  read.mockResolvedValue(responses[responses.length - 1])
  const add = vi.spyOn(store, 'addAgentPermission').mockResolvedValue({})
  const remove = vi.spyOn(store, 'removeAgentPermission').mockResolvedValue({})
  const wrapper = mount(AgentPermissionsMatrix, { attachTo: document.body })
  await flushPromises()
  return { wrapper, add, remove, read }
}

// Columns are sorted by name: admin-x, carol-a, carol-b.
const COLS = ['admin-x', 'carol-a', 'carol-b']
function cell(wrapper, source, target) {
  const row = wrapper.findAll('tbody tr').find(r => r.find('th').text().startsWith(source + ' '))
  return row.findAll('td')[COLS.indexOf(target)]
}
async function select(wrapper, source, target) {
  await cell(wrapper, source, target).trigger('click')
  await flushPromises()
}
const button = (wrapper, text) => wrapper.findAll('button').find(b => b.text().startsWith(text))
async function headerAction(wrapper, kind, agent, label) {
  const title = kind === 'row' ? `Row actions for ${agent} →` : `Column actions for → ${agent}`
  await wrapper.find(`button[title="${title}"]`).trigger('click')
  await wrapper.findAll('button').find(b => b.text() === label).trigger('click')
  await flushPromises()
}

describe('AgentPermissionsMatrix — grants the owner cannot use (mounted)', () => {
  beforeEach(() => { vi.restoreAllMocks(); document.body.innerHTML = '' })

  it('marks a granted pair with no effect in words, and the rail says why and keeps Revoke', async () => {
    const { wrapper } = await mountMatrix(marked())
    const mark = cell(wrapper, 'carol-a', 'admin-x').find('[aria-label]')
    expect(mark.attributes('aria-label')).toBe('granted, but has no effect')
    expect(cell(wrapper, 'carol-a', 'carol-b').find('[aria-label]').attributes('aria-label')).toBe('granted')

    await select(wrapper, 'carol-a', 'admin-x')
    expect(wrapper.text()).toContain(fill(GRANTED, 'carol-a', 'admin-x'))
    expect(wrapper.text()).not.toContain('carol-a may call admin-x')
    const revoke = button(wrapper, 'Revoke carol-a → admin-x')
    expect(revoke.element.disabled).toBe(false)
  })

  it('a pair the owner cannot use cannot be granted from the rail; a usable one can', async () => {
    const { wrapper, add } = await mountMatrix(marked())
    await select(wrapper, 'carol-b', 'admin-x')
    expect(wrapper.text()).toContain(fill(NOT_GRANTED, 'carol-b', 'admin-x'))
    const grant = button(wrapper, 'Grant carol-b → admin-x')
    expect(grant.element.disabled).toBe(true)
    await grant.trigger('click')
    expect(add).not.toHaveBeenCalled()

    await select(wrapper, 'carol-b', 'carol-a')
    expect(wrapper.text()).not.toContain('No effect')
    expect(button(wrapper, 'Grant carol-b → carol-a').element.disabled).toBe(false)
  })

  it('Grant reverse is disabled when the reverse pair is one its owner cannot use, and the reason is shown next to it', async () => {
    const data = marked()
    data.edges.push(edge('admin-x', 'carol-b', { owner_has_access: true }))
    const { wrapper } = await mountMatrix(data)
    const reverseNote = () => wrapper.find('[data-testid="matrix-reverse-owner-access-note"]')
    // admin-x -> carol-b is usable; the reverse carol-b -> admin-x is not.
    await select(wrapper, 'admin-x', 'carol-b')
    const reverse = button(wrapper, 'Grant reverse (carol-b → admin-x)')
    expect(reverse.element.disabled).toBe(true)
    // The reason is visible text, not only a title: a disabled button takes no
    // focus, so a title on it is out of reach for a keyboard or screen reader.
    expect(reverseNote().exists()).toBe(true)
    expect(reverseNote().isVisible()).toBe(true)
    expect(reverseNote().text()).toBe(fill(NOT_GRANTED, 'carol-b', 'admin-x'))
    expect(reverse.attributes('aria-describedby')).toBe(reverseNote().attributes('id'))
    // carol-a -> carol-b's reverse carol-b -> carol-a is usable.
    await select(wrapper, 'carol-a', 'carol-b')
    const usable = button(wrapper, 'Grant reverse (carol-b → carol-a)')
    expect(usable.element.disabled).toBe(false)
    expect(reverseNote().exists()).toBe(false)
    expect(usable.attributes('aria-describedby')).toBeUndefined()
  })

  it('row and column Grant all skip the pairs the owner cannot use and say how many', async () => {
    const { wrapper, add } = await mountMatrix(marked())
    await headerAction(wrapper, 'row', 'carol-b', 'Grant all')
    expect(add.mock.calls).toEqual([['carol-b', 'carol-a']])
    expect(wrapper.text()).toContain("Granted 1 pair. 1 skipped: the owner can't open the target.")

    add.mockClear()
    await headerAction(wrapper, 'col', 'carol-a', 'Grant all')
    // admin-x -> carol-a is usable (admin's row marks nothing); carol-b -> carol-a
    // has no grant in the (unchanged) refreshed data and is usable too.
    expect(add.mock.calls).toEqual([['admin-x', 'carol-a'], ['carol-b', 'carol-a']])
  })

  it('a Grant all where every pair is skipped claims no grant', async () => {
    const data = marked()
    data.agents = data.agents.filter(a => a.name !== 'carol-b')
    data.edges = []
    const { wrapper, add } = await mountMatrix(data)
    await headerAction(wrapper, 'row', 'carol-a', 'Grant all')
    expect(add).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain("1 skipped: the owner can't open the target.")
    expect(wrapper.text()).not.toContain('Granted 0')
    expect(wrapper.text()).not.toContain('Nothing to change.')
    // Nothing failed, so it is not shown as an error.
    const note = wrapper.find('[data-testid="matrix-result"]')
    expect(note.attributes('data-result')).toBe('notice')
    expect(note.classes().some(c => c.includes('status-danger'))).toBe(false)
  })

  it('Copy grants checks the row being copied into, not the row copied from', async () => {
    // admin-y (admin's) may call admin-x; carol-a may call admin-x (no effect) and carol-b.
    const world = (adminYGrant = true) => ({
      agents: [
        { name: 'admin-x', is_owner: true, owner_cannot_open: [] },
        { name: 'admin-y', is_owner: true, owner_cannot_open: [] },
        { name: 'carol-a', is_owner: false, owner_cannot_open: ['admin-x', 'admin-y'] },
        { name: 'carol-b', is_owner: false, owner_cannot_open: ['admin-x', 'admin-y'] },
      ],
      edges: [
        ...(adminYGrant ? [edge('admin-y', 'admin-x', { owner_has_access: true })] : []),
        edge('carol-a', 'admin-x', { owner_has_access: false }),
        edge('carol-a', 'carol-b', { owner_has_access: true }),
      ],
    })
    const copy = async (wrapper, to, from) => {
      await wrapper.find(`button[title="Row actions for ${to} →"]`).trigger('click')
      await wrapper.find('select').setValue(from)
      await flushPromises()
    }

    // Onto carol-b from admin-y: admin-y's grant works, but carol-b's owner
    // can't open admin-x, so it is skipped.
    const one = await mountMatrix(world())
    await copy(one.wrapper, 'carol-b', 'admin-y')
    expect(one.add).not.toHaveBeenCalled()
    expect(one.wrapper.text()).toContain("1 skipped: the owner can't open the target.")

    // Onto admin-y from carol-a: carol-a's grant to admin-x does nothing, but
    // admin-y's owner opens it, so both of carol-a's targets are copied.
    const two = await mountMatrix(world(false))
    await copy(two.wrapper, 'admin-y', 'carol-a')
    expect(two.add.mock.calls).toEqual([['admin-y', 'admin-x'], ['admin-y', 'carol-b']])
  })

  it('Revoke all still removes a grant that has no effect', async () => {
    const { wrapper, remove } = await mountMatrix(marked())
    await headerAction(wrapper, 'row', 'carol-a', 'Revoke all')
    expect(remove.mock.calls).toEqual([['carol-a', 'admin-x'], ['carol-a', 'carol-b']])
  })

  it('the toolbar counts the grants with no effect, and says nothing when there are none', async () => {
    const { wrapper } = await mountMatrix(marked())
    expect(wrapper.text()).toContain('2 grants / 6 possible · 1 with no effect')
    const old = await mountMatrix(plain())
    expect(old.wrapper.text()).toContain('2 grants / 6 possible')
    expect(old.wrapper.text()).not.toContain('with no effect')
  })

  it('owner data is re-read after a write: a share made elsewhere clears the mark', async () => {
    const after = marked()
    after.agents.forEach(a => { a.owner_cannot_open = [] })
    after.edges = after.edges.map(e => ({ ...e, owner_has_access: true }))
    after.edges.push(edge('carol-b', 'carol-a', { owner_has_access: true }))
    const { wrapper } = await mountMatrix(marked(), after)
    expect(cell(wrapper, 'carol-a', 'admin-x').find('[aria-label]').attributes('aria-label')).toBe('granted, but has no effect')
    await select(wrapper, 'carol-b', 'carol-a')
    await button(wrapper, 'Grant carol-b → carol-a').trigger('click')
    await flushPromises()
    expect(cell(wrapper, 'carol-a', 'admin-x').find('[aria-label]').attributes('aria-label')).toBe('granted')
    await select(wrapper, 'carol-b', 'admin-x')
    expect(button(wrapper, 'Grant carol-b → admin-x').element.disabled).toBe(false)
    expect(wrapper.text()).not.toContain('with no effect')
  })

  it('owner data is re-read when the page is looked at again: a share made in another tab enables Grant', async () => {
    const after = marked()
    after.agents.forEach(a => { a.owner_cannot_open = [] })
    after.edges = after.edges.map(e => ({ ...e, owner_has_access: true }))
    const { wrapper, read } = await mountMatrix(marked(), after)
    const visibility = vi.spyOn(document, 'visibilityState', 'get')
    try {
      await select(wrapper, 'carol-b', 'admin-x')
      expect(button(wrapper, 'Grant carol-b → admin-x').element.disabled).toBe(true)
      const reads = read.mock.calls.length

      // Leaving the tab reads nothing.
      visibility.mockReturnValue('hidden')
      document.dispatchEvent(new Event('visibilitychange'))
      await flushPromises()
      expect(read.mock.calls.length).toBe(reads)

      // Coming back re-reads, and the share made meanwhile clears the mark.
      visibility.mockReturnValue('visible')
      document.dispatchEvent(new Event('visibilitychange'))
      await flushPromises()
      expect(read.mock.calls.length).toBe(reads + 1)
      expect(button(wrapper, 'Grant carol-b → admin-x').element.disabled).toBe(false)
      expect(cell(wrapper, 'carol-a', 'admin-x').find('[aria-label]').attributes('aria-label')).toBe('granted')

      // Once the page is gone it stops listening.
      wrapper.unmount()
      document.dispatchEvent(new Event('visibilitychange'))
      await flushPromises()
      expect(read.mock.calls.length).toBe(reads + 1)
    } finally {
      visibility.mockRestore()
    }
  })

  it('a re-read on return that answers after a later write is not applied over it', async () => {
    const granted = marked()
    granted.edges.push(edge('carol-b', 'carol-a', { owner_has_access: true }))
    const { wrapper, read } = await mountMatrix(marked())
    let answerOld
    read.mockImplementationOnce(() => new Promise(r => { answerOld = r }))
    read.mockResolvedValueOnce(granted)
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
    try {
      document.dispatchEvent(new Event('visibilitychange'))   // slow read, started first
      await select(wrapper, 'carol-b', 'carol-a')
      await button(wrapper, 'Grant carol-b → carol-a').trigger('click')
      await flushPromises()                                    // the write's read, answered
      expect(cell(wrapper, 'carol-b', 'carol-a').find('[aria-label]').attributes('aria-label')).toBe('granted')
      answerOld(marked())                                      // the older answer arrives last
      await flushPromises()
      expect(cell(wrapper, 'carol-b', 'carol-a').find('[aria-label]').exists()).toBe(true)
    } finally {
      visibility.mockRestore()
      wrapper.unmount()
    }
  })

  it('an edge marked on its own is enough to mark its cell', async () => {
    // The edge field alone, with no row list (each is read on its own).
    const data = marked()
    data.agents.forEach(a => { delete a.owner_cannot_open })
    const { wrapper } = await mountMatrix(data)
    expect(cell(wrapper, 'carol-a', 'admin-x').find('[aria-label]').attributes('aria-label')).toBe('granted, but has no effect')
    expect(wrapper.text()).toContain('2 grants / 6 possible · 1 with no effect')
  })

  it('a response without the fields renders and grants as before', async () => {
    const { wrapper, add } = await mountMatrix(plain())
    expect(cell(wrapper, 'carol-a', 'admin-x').find('[aria-label]').attributes('aria-label')).toBe('granted')
    await select(wrapper, 'carol-b', 'admin-x')
    expect(wrapper.text()).not.toContain('No effect')
    expect(button(wrapper, 'Grant carol-b → admin-x').element.disabled).toBe(false)
    await headerAction(wrapper, 'row', 'carol-b', 'Grant all')
    expect(add.mock.calls).toEqual([['carol-b', 'admin-x'], ['carol-b', 'carol-a']])
    expect(wrapper.text()).toContain('Granted 2 pairs.')
  })
})
