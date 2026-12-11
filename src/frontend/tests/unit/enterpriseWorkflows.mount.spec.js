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

  it('list: empty only after a load that succeeded with none; ready lists names, never slugs', async () => {
    setReader({ list: async () => [] })
    const w = mountView(WorkflowsList)
    await flushPromises()
    expect(w.get('[data-testid="workflow-page-empty"]').text()).toContain('No workflows yet')

    setActivePinia(createPinia())
    setReader({ list: async () => [{ slug: 'release-note-x1', name: 'Release note' }] })
    const w2 = mountView(WorkflowsList)
    await flushPromises()
    expect(w2.get('[data-testid="workflow-list"]').text()).toContain('Release note')
    expect(w2.text()).not.toContain('release-note-x1')
    expect(w2.findAllComponents(RouterLinkStub).map((l) => l.props('to'))).toContain('/enterprise/workflows/release-note-x1')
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
    setReader({ workflow: async (slug) => ({ name: `Release note`, steps: STEPS, pills: { k1: { text: '1 running', tone: 'info' } }, _slug: slug }) })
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
