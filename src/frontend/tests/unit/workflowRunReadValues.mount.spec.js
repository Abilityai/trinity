// @vitest-environment jsdom
/**
 * trinity-enterprise#1549 review (trinity#5252, smaller 5): values a person
 * asked for with "Read it" stay on screen across the page's 30 s re-read, and
 * when that re-read can no longer give them the button comes back with the
 * reason. Before: the poll re-read the step without values, the values went
 * blank, and the button stayed hidden.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises, RouterLinkStub } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { reactive } from 'vue'

vi.mock('axios', () => {
  const inst = {
    get: vi.fn(), post: vi.fn(),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    defaults: { headers: { common: {} } },
  }
  return { default: { ...inst, create: () => inst } }
})
globalThis.ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} }
const route = reactive({ params: { slug: 'notes', runNo: '5' } })
vi.mock('vue-router', async (orig) => ({ ...(await orig()), useRoute: () => route }))

import WorkflowRun from '../../src/views/enterprise/workflows/WorkflowRun.vue'
import { setReader, POLL_MS } from '../../src/stores/workflows'

const stubs = { NavBar: true, 'router-link': RouterLinkStub, RouterLink: RouterLinkStub }
const RUN = {
  id: 'run-5', run_no: 5, title: 'Run 5', workflowName: 'Notes', state: 'succeeded', state_text: 'Done',
  steps: [{ key: 'draft', name: 'Draft', agent: 'ruby', kind: 'ai', kind_label: 'AI', after: [] }],
  pageSteps: [{ key: 'draft', name: 'Draft', who: 'ruby', kind: 'ai', kind_label: 'AI', state: 'accepted', state_text: 'Done' }],
  states: { draft: 'done' }, header: {}, may: {}, may_text: {}, waits_for: null, stop_line: null, decision: null,
}
const STEP = { key: 'draft', name: 'Draft', state_text: 'Done', given_text: 'Given 1 field: topic.', produced_text: 'Produced 1 field: summary.',
  tries_text: 'Ran once.', tries: [], values_text: 'People who can open ruby can ask for the values.' }
const WITH_VALUES = { ...STEP, given_values: { topic: 'Launch' }, produced_values: { summary: 'Short note' } }

let valuesAllowed
beforeEach(() => {
  setActivePinia(createPinia())
  vi.useFakeTimers()
  valuesAllowed = true
  setReader({
    run: async () => RUN,
    events: async () => ({ events: [], total: 0, latest: 8 }),
    step: async (_s, _r, _k, values) => {
      if (!values) return STEP
      if (valuesAllowed) return WITH_VALUES
      throw { response: { status: 404 } }
    },
  })
})
afterEach(() => { vi.useRealTimers(); setReader(null) })

async function readIt() {
  const w = mount(WorkflowRun, { global: { stubs } })
  await flushPromises()
  await w.findAll('[data-testid="run-step-row"]')[0].trigger('click')
  await flushPromises()
  await w.get('[data-testid="step-read"]').trigger('click')
  await flushPromises()
  expect(w.get('[data-testid="run-step-panel"]').text()).toContain('Short note')
  return w
}
async function poll() {
  await vi.advanceTimersByTimeAsync(POLL_MS + 10)
  await flushPromises()
}

describe('"Read it" values across the page\'s re-read (trinity#5252 smaller 5)', () => {
  it('the values stay after the 30 s re-read', async () => {
    const w = await readIt()
    await poll()
    expect(w.get('[data-testid="run-step-panel"]').text()).toContain('Short note')
    expect(w.get('[data-testid="run-step-panel"]').text()).toContain('Launch')
  })

  it('a re-read that may no longer give them: the values go and "Read it" comes back with the reason', async () => {
    const w = await readIt()
    valuesAllowed = false
    await poll()
    const panel = w.get('[data-testid="run-step-panel"]')
    expect(panel.text()).not.toContain('Short note')
    expect(panel.find('[data-testid="step-read"]').exists()).toBe(true)
    expect(panel.find('[data-testid="step-values-refused"]').exists()).toBe(true)
  })
})
