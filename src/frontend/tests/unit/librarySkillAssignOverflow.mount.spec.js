// @vitest-environment jsdom
/**
 * Regression test: long agent display labels in the Library -> Skills card grid
 * must not cause the native `<select>` to overflow its card and push the Assign
 * button into the neighboring column.
 *
 * Mounts the real `LibrarySkillsSection`, `AssignedAgents`, and `LibrarySkillSets`
 * components (jsdom cannot compute layout boxes, so this pins the full CSS
 * width-containment chain across the grid item, card, flex row, `<select>`, and
 * `shrink-0` action button — matching `librarySkillsFilter.mount.spec.js`).
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { mount, flushPromises, enableAutoUnmount } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'

const { api } = vi.hoisted(() => ({
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}))
vi.mock('@/api', () => ({ default: api }))
vi.mock('@/stores/auth', () => ({
  useAuthStore: () => ({ role: 'admin', isAuthenticated: true }),
}))

import LibrarySkillsSection from '../../src/components/LibrarySkillsSection.vue'

enableAutoUnmount(afterEach)

const LONG_AGENT = {
  name: 'chief-platform-architect',
  display_label: 'Chief Platform Operations Architect, Infrastructure and Delivery',
}

const LIBRARY = [
  { name: 'backlog', description: 'Track upcoming tasks', source_id: 'src_a', source_name: 'Team', category: 'ops' },
  { name: 'roadmap', description: 'Long-term planning', source_id: 'src_a', source_name: 'Team', category: 'ops' },
]

const LIB_SETS = [
  {
    name: 'core-ops',
    source_id: 'src_a',
    source_name: 'Team',
    shadowed_by: [],
    status: 'ok',
    problems: [],
    members: [{ name: 'backlog', present: true, version: 'abcdef1234', shadowed_source: null }],
    requires: { env: [] },
    schedules: [],
  },
]

beforeEach(() => {
  setActivePinia(createPinia())
  for (const fn of Object.values(api)) fn.mockReset()
  api.get.mockImplementation((url) => {
    if (url === '/api/skills/library/status') {
      return Promise.resolve({ data: { configured: true, cloned: true, skill_count: LIBRARY.length } })
    }
    if (url === '/api/skills/library') return Promise.resolve({ data: LIBRARY })
    if (url === '/api/skills/library/sets') return Promise.resolve({ data: LIB_SETS })
    if (url === '/api/skills/assignments') {
      return Promise.resolve({
        data: {
          assignments: {
            retired: [{ name: 'other-agent', display_label: 'Other Agent' }],
          },
          scope: 'all',
          assignable_agents: [LONG_AGENT],
        },
      })
    }
    return Promise.resolve({ data: [] })
  })
})

async function mountLibrary() {
  const wrapper = mount(LibrarySkillsSection, {
    attachTo: document.body,
    global: { stubs: { 'router-link': true } },
  })
  await flushPromises()
  return wrapper
}

describe('Library -> Skills assign select overflow containment', () => {
  it('constrains the skill card grid item, card, flex row, select, and Assign button for long agent labels', async () => {
    const w = await mountLibrary()
    const item = w.find('[data-testid="library-skill-backlog"]')
    expect(item.exists()).toBe(true)
    expect(item.classes()).toContain('min-w-0')

    const card = item.element.firstElementChild
    expect([...card.classList]).toEqual(expect.arrayContaining(['flex', 'flex-col', 'min-w-0']))

    const select = item.find('select')
    expect(select.exists()).toBe(true)
    expect(select.text()).toContain(LONG_AGENT.display_label)
    expect(select.classes()).toEqual(
      expect.arrayContaining(['min-w-0', 'flex-1', 'w-full', 'max-w-full', 'truncate']),
    )

    const row = select.element.parentElement
    expect([...row.classList]).toEqual(expect.arrayContaining(['flex', 'w-full', 'min-w-0']))

    const assignedRoot = row.parentElement
    expect([...assignedRoot.classList]).toContain('min-w-0')

    const button = item.findAll('button').find((b) => b.text() === 'Assign')
    expect(button).toBeDefined()
    expect(button.classes()).toContain('shrink-0')

    api.post.mockResolvedValue({ data: { success: true } })
    await select.setValue(LONG_AGENT.name)
    await button.trigger('click')
    await flushPromises()
    expect(api.post).toHaveBeenCalledWith(
      `/api/agents/${LONG_AGENT.name}/skills/backlog`,
      {},
      { timeout: 45000 },
    )
  })

  it('constrains orphaned assignment cards and skill-set assign rows with long agent labels', async () => {
    const w = await mountLibrary()

    // Orphaned assignments section also embeds AssignedAgents
    const orphanedHeading = w.findAll('h3').find((h) => h.text().includes('Assigned but no longer in the library'))
    expect(orphanedHeading).toBeDefined()
    const orphanedItem = orphanedHeading.element.parentElement.querySelector('ul > li')
    expect([...orphanedItem.classList]).toContain('min-w-0')
    expect([...orphanedItem.firstElementChild.classList]).toContain('min-w-0')

    // Skill-set assign row above the grid
    const setCard = w.find('[data-testid="library-set-core-ops"]')
    expect(setCard.exists()).toBe(true)
    expect(setCard.classes()).toContain('min-w-0')
    expect([...setCard.element.parentElement.classList]).toContain('min-w-0')

    const setPickerSelect = w.find('[data-testid="library-set-picker-core-ops"]')
    expect(setPickerSelect.exists()).toBe(true)
    expect(setPickerSelect.text()).toContain(LONG_AGENT.display_label)
    const setPickerRoot = setPickerSelect.element.closest('div').parentElement
    expect([...setPickerRoot.classList]).toEqual(expect.arrayContaining(['min-w-0', 'max-w-full']))
    expect([...setPickerRoot.parentElement.classList]).toEqual(expect.arrayContaining(['flex', 'w-full', 'min-w-0']))

    const setAssignBtn = w.find('[data-testid="library-set-assign-core-ops"]')
    expect(setAssignBtn.exists()).toBe(true)
    expect(setAssignBtn.classes()).toContain('shrink-0')
  })
})
