// @vitest-environment jsdom
/**
 * The six workflow screens after the redesign pass (chain-ent1549, mockups v2),
 * mounted: one test per page for the drawn shape. Picture first (a number has a
 * short label, its sentence is a `title`), one grid (one-line rows), and people
 * and agents as an avatar with a short name (the part of an email before `@`).
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises, RouterLinkStub } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { reactive } from 'vue'

vi.mock('axios', () => {
  const inst = { get: vi.fn(() => Promise.resolve({ data: {} })), post: vi.fn(), interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } }, defaults: { headers: { common: {} } } }
  return { default: { ...inst, create: () => inst } }
})
globalThis.ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} }
const route = reactive({ params: {} })
vi.mock('vue-router', async (orig) => ({ ...(await orig()), useRoute: () => route }))

import WorkflowsList from '../../src/views/enterprise/workflows/WorkflowsList.vue'
import { setReader } from '../../src/stores/workflows'

const stubs = { NavBar: true, 'router-link': RouterLinkStub, RouterLink: RouterLinkStub }

beforeEach(() => {
  setActivePinia(createPinia())
  route.params = {}
})

describe('1 — All workflows', () => {
  const ITEM = {
    id: 'wf-1', slug: 'release-note', name: 'Release note', status: 'active', status_text: 'Active: runs start.',
    saved_by_email: 'dana@example.com', saved_by_text: 'Saved by dana@example.com.',
    steps: [
      { name: 'Draft', kind: 'ai', kind_label: 'AI' },
      { name: 'Count', kind: 'script', kind_label: 'Script' },
      { name: 'Approve', kind: 'person', kind_label: 'Person' },
    ],
    agents: ['ruby', 'sage', 'piper', 'quinn', 'zed'], open_runs: 3, waiting_on_person: 3,
    last_run: { label: 'Run 28', state: 'running', display_state: 'waiting_on_person', state_text: 'Waiting for a person', at_text: 'Today 00:39' },
    right_first_time: { share: 0.95, text: '95% of the 20 runs finished with no retry.' },
  }
  const QUIET = { ...ITEM, slug: 'weekly', name: 'Weekly numbers', status: 'paused', status_text: 'Paused', agents: ['piper'],
    open_runs: 0, waiting_on_person: 0, last_run: null, right_first_time: { share: null, text: 'No runs yet.' } }

  it('one-line rows: state dot by the name, icon strip, avatar stack, waiting chip, last-run dot, right-first-time bar', async () => {
    setReader({ list: async () => ({ workflows: [ITEM, QUIET] }) })
    const w = mount(WorkflowsList, { global: { stubs } })
    await flushPromises()
    expect(w.get('[data-testid="workflow-count"]').text()).toBe('2')
    const [row, quiet] = w.findAll('[data-testid="workflow-row"]')
    // State is the dot by the name; no State or Saved by column.
    const heads = w.findAll('thead th').map((t) => t.text())
    expect(heads).toEqual(['Workflow', 'Steps', 'Agents', 'Open', 'Waiting', 'Last run', 'Right first time'])
    expect(row.get('[data-testid="workflow-status-dot"]').attributes('title')).toBe('Active: runs start.')
    expect(row.get('[data-testid="workflow-status-dot"]').classes().join(' ')).toContain('status-success')
    expect(quiet.get('[data-testid="workflow-status-dot"]').classes().join(' ')).toContain('status-warning')
    // Steps: one icon per step, the name and kind in the title.
    const icons = row.findAll('[data-testid="workflow-step-strip"] [data-testid="workflow-kind-icon"]')
    expect(icons.map((i) => i.attributes('title'))).toEqual(['Draft: AI', 'Count: Script', 'Approve: Person'])
    // Agents: avatars, at most four, then +N; names in the title.
    const avatars = row.findAll('[data-testid="workflow-agents"] [data-testid="workflow-person"]')
    expect(avatars).toHaveLength(4)
    expect(row.get('[data-testid="workflow-agents"]').text()).toContain('+1')
    // Waiting chip; an en dash where nothing waits.
    expect(row.get('[data-testid="workflow-waiting"]').text()).toBe('3')
    expect(quiet.find('[data-testid="workflow-waiting"]').exists()).toBe(false)
    expect(quiet.findAll('td')[4].text()).toBe('–')
    // Last run: a state dot, the label and the time.
    expect(row.get('[data-testid="workflow-last-run-state"]').classes().join(' ')).toContain('status-urgent')
    expect(row.get('[data-testid="workflow-last-run"]').text()).toMatch(/Run 28\s*Today 00:39/)
    // Right first time: a bar and the number; the sentence is the title.
    expect(row.get('[data-testid="workflow-rft"]').text()).toBe('95%')
    expect(row.findAll('td')[6].attributes('title')).toBe('95% of the 20 runs finished with no retry.')
    expect(quiet.get('[data-testid="workflow-rft"]').text()).toBe('–')
    // No sentence on the page: no saved-by, no description.
    expect(w.text()).not.toContain('Saved by')
    expect(w.text()).not.toContain('Repeatable work')
  })
})
