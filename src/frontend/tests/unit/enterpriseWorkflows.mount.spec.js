// @vitest-environment jsdom
/**
 * trinity-enterprise#1551 — the Workflows card, the three routes and their
 * page shells. The card shows as live only when `workflow_runs` is entitled;
 * the routes carry the same gate shape as /enterprise/audit; each shell renders
 * loading, failed-to-load, empty and ready, in plain words (no slug, no key).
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

import Index from '../../src/views/enterprise/Index.vue'
import WorkflowsList from '../../src/views/enterprise/workflows/WorkflowsList.vue'
import WorkflowDetail from '../../src/views/enterprise/workflows/WorkflowDetail.vue'
import WorkflowRun from '../../src/views/enterprise/workflows/WorkflowRun.vue'
import { routes } from '../../src/router'
import { useEnterpriseStore } from '../../src/stores/enterprise'
import { setReader } from '../../src/stores/workflows'

const NO_READER_MESSAGE = "Workflows can't be read right now."
const fail = async () => { throw new Error(NO_READER_MESSAGE) }

const stubs = { NavBar: true, 'router-link': RouterLinkStub, RouterLink: RouterLinkStub }
const mountView = (C) => mount(C, { global: { stubs } })

const STEPS = [
  { key: 'k1', name: 'Draft the note', agent: 'ruby', kind: 'ai' },
  { key: 'k2', name: 'Publish', agent: 'corbin', kind: 'script', after: ['k1'], irreversible: true },
]

const LIST_ITEM = {
  id: 'wf-id-1', slug: 'release-note-x1', name: 'Release note', status: 'active', status_text: 'Active',
  version_no: 3, saved_by_email: 'dana@example.com', saved_by_text: 'Saved by dana@example.com.',
  steps: [
    { name: 'Draft', kind: 'ai', kind_label: 'AI' },
    { name: 'Count', kind: 'script', kind_label: 'Script' },
    { name: 'Approve', kind: 'person', kind_label: 'Person' },
  ],
  agents: ['ruby', 'corbin'], open_runs: 3, queued_runs: 0, waiting_on_person: 2, stopped_runs: 0,
  last_run: { run_no: 44, label: 'Run 44', state: 'running', state_text: 'Running', at: '2026-12-01T09:00:00Z' },
  right_first_time: { share: 0.88, text: '88% of the 8 runs…' },
}

beforeEach(() => {
  setActivePinia(createPinia())
  setReader({ list: fail, workflow: fail, board: fail, run: fail, setup: fail })
  route.params = {}
})

describe('Enterprise page — Workflows card', () => {
  function cardOf(w) {
    return w.findAll('h3').find((h) => h.text() === 'Workflows')
  }
  it('links to /enterprise/workflows only when workflow_runs is entitled', async () => {
    const store = useEnterpriseStore()
    store.loadFeatureFlags = vi.fn()
    store.enterpriseFeatures = ['audit']
    const w = mountView(Index)
    expect(cardOf(w)).toBeTruthy()
    expect(w.findAllComponents(RouterLinkStub).map((l) => l.props('to'))).not.toContain('/enterprise/workflows')
    expect(cardOf(w).element.parentElement.textContent).toContain('Not licensed')

    store.enterpriseFeatures = ['audit', 'workflow_runs']
    await flushPromises()
    expect(w.findAllComponents(RouterLinkStub).map((l) => l.props('to'))).toContain('/enterprise/workflows')
  })
})

describe('Workflows routes', () => {
  const audit = routes.find((r) => r.path === '/enterprise/audit')
  it.each([
    '/enterprise/workflows',
    '/enterprise/workflows/:slug',
    '/enterprise/workflows/:slug/runs/:runNo',
  ])('%s is gated like /enterprise/audit, on workflow_runs', (path) => {
    const r = routes.find((x) => x.path === path)
    expect(r).toBeTruthy()
    expect(r.meta.requiresAuth).toBe(audit.meta.requiresAuth)
    expect(r.meta.requiresEntitlement).toBe('workflow_runs')
  })
})

describe('Workflows page shells', () => {
  it('list: loading before the load ends, failed in plain words when the read fails', async () => {
    const w = mountView(WorkflowsList)
    expect(w.find('[data-testid="workflow-page-loading"]').exists()).toBe(true)
    await flushPromises()
    const failed = w.get('[data-testid="load-failed"]')
    expect(failed.text()).toContain("Couldn't load workflows")
    expect(failed.text()).toContain(NO_READER_MESSAGE)
    expect(w.find('[data-testid="workflow-page-empty"]').exists()).toBe(false)
  })

  it('list: empty only after a load that succeeded with none, with the server sentence', async () => {
    setReader({ list: async () => ({ workflows: [], empty_text: 'No workflow you can see yet.' }) })
    const w = mountView(WorkflowsList)
    await flushPromises()
    expect(w.get('[data-testid="workflow-page-empty"]').text()).toContain('No workflow you can see yet.')
  })

  it('list: ready shows the table and three tiles in words, never a slug, id or code', async () => {
    setReader({ list: async () => ({ workflows: [LIST_ITEM] }) })
    const w = mountView(WorkflowsList)
    await flushPromises()
    const table = w.get('[data-testid="workflow-list"]')
    expect(table.text()).toContain('Release note')
    expect(w.get('[data-testid="workflow-agents"]').attributes('title')).toBe('ruby, corbin')
    expect(w.get('[data-testid="workflow-waiting"]').text()).toBe('2')
    expect(table.text()).toContain('88%')
    expect(table.text()).toContain('Run 44')
    expect(w.get('[data-testid="workflow-status-dot"]').attributes('title')).toBeTruthy()
    // Redesign (mockup v2): no Saved by column, no tiles, no explanatory sentence.
    expect(table.text()).not.toContain('dana@example.com')
    expect(w.find('[data-testid="workflow-list-tiles"]').exists()).toBe(false)
    expect(w.get('[data-testid="workflow-step-strip"]').findAll('[data-testid="workflow-kind-icon"]').map((i) => i.attributes('data-kind'))).toEqual(['ai', 'script', 'person'])
    expect(w.text()).not.toMatch(/release-note-x1|wf-id-1|not_active|awaiting|\bactive\b(?!,)/)
    expect(w.findAllComponents(RouterLinkStub).map((l) => l.props('to'))).toContain('/enterprise/workflows/release-note-x1')
  })

  it('workflow: tabs Flow, Board, Measures, Setup; Flow draws the diagram; failed and empty states', async () => {
    route.params = { slug: 'release-note-x1' }
    const w = mountView(WorkflowDetail)
    await flushPromises()
    expect(w.find('[data-testid="load-failed"]').exists()).toBe(true)
    expect(w.text()).not.toContain('release-note-x1')

    setActivePinia(createPinia())
    setReader({ workflow: async () => ({ name: 'Release note', steps: [] }) })
    const empty = mountView(WorkflowDetail)
    await flushPromises()
    expect(empty.get('[data-testid="workflow-page-empty"]').text()).toContain('no steps yet')

    setActivePinia(createPinia())
    setReader({ workflow: async (slug) => ({ name: `Release note`, steps: STEPS.map((s) => (s.key === 'k1' ? { ...s, open_runs: 1 } : s)), _slug: slug }) })
    const ready = mountView(WorkflowDetail)
    await flushPromises()
    expect(ready.get('[data-testid="workflow-title"]').text()).toBe('Release note')
    const tabs = ready.findAll('[role="tab"]').map((t) => t.text())
    expect(tabs).toEqual(expect.arrayContaining(['Flow', 'Board', 'Measures', 'Setup']))
    expect(ready.get('[data-testid="workflow-flow-canvas"]').text()).toContain('Draft the note')
    expect(ready.text()).toContain('1 running')
    expect(ready.text()).not.toMatch(/release-note-x1|\bk1\b|\bk2\b/)
  })

  it('run: failed when the read fails; ready colours the steps by this run', async () => {
    route.params = { slug: 'release-note-x1', runNo: '44' }
    const w = mountView(WorkflowRun)
    await flushPromises()
    expect(w.get('[data-testid="load-failed"]').text()).toContain("Couldn't load this run")

    setActivePinia(createPinia())
    setReader({ run: async (slug, no) => ({ title: `Run ${no}`, workflowName: 'Release note', steps: STEPS, states: { k1: 'done', k2: 'not_started' } }) })
    const ready = mountView(WorkflowRun)
    await flushPromises()
    expect(ready.get('[data-testid="workflow-run-title"]').text()).toBe('Run 44')
    const states = ready.get('[data-testid="workflow-flow-canvas"]').findAll('[data-testid="workflow-step-state"]').map((s) => s.text())
    expect(states).toEqual(['Done', 'Not started'])
    expect(ready.text()).not.toContain('release-note-x1')
  })
})
