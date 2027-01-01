// @vitest-environment jsdom
/**
 * #5389 — the run and schedule pages of an OpenCode agent, MOUNTED.
 *
 * The server says which figures of an OpenCode run are not known
 * (`cost_unreported`, `cost_unreported_count`, a null `context_max`) and which
 * model a schedule's runs use (`run_model`, `run_model_source`). Each page here
 * shows that in words, and never `$0`, the platform's Claude default or a
 * percentage of a window that is not known. An agent on another runtime carries
 * none of those fields, and its pages read as they did: every case has that twin.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { nextTick } from 'vue'

const server = vi.hoisted(() => ({ get: null }))
vi.mock('axios', () => {
  const instance = {
    get: vi.fn((...a) => server.get(...a)),
    post: vi.fn(async () => ({ data: {} })),
    put: vi.fn(async () => ({ data: {} })),
    delete: vi.fn(async () => ({ data: {} })),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
  }
  return { default: { ...instance, create: vi.fn(() => instance) } }
})
vi.mock('vue-router', () => ({
  useRoute: () => ({ params: { name: 'fin', executionId: 'run-1' }, query: {} }),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), back: vi.fn() }),
}))

import AgentTile from '../../src/components/AgentTile.vue'
import ExecutionsPanel from '../../src/components/ExecutionsPanel.vue'
import ScheduleAnalyticsCard from '../../src/components/ScheduleAnalyticsCard.vue'
import SchedulesPanel from '../../src/components/SchedulesPanel.vue'
import TasksPanel from '../../src/components/TasksPanel.vue'
import ExecutionDetail from '../../src/views/ExecutionDetail.vue'
import { useFleetGridStore } from '../../src/stores/fleetGrid'
import { useNetworkStore } from '../../src/stores/network'

const PLATFORM_DEFAULT = 'claude-sentinel-default'
const LEVEL = 'included-large'

const run = (over = {}) => ({
  id: 'run-1', schedule_id: 's1', agent_name: 'fin', status: 'success', message: 'weekly recon',
  triggered_by: 'schedule', started_at: '2026-12-22T10:00:00Z', completed_at: '2026-12-22T10:01:00Z',
  duration_ms: 60000, response: 'done', error: null, cost: null, model_used: LEVEL,
  context_used: 91300, context_max: 200000, ...over,
})
const schedule = (over = {}) => ({
  id: 's1', agent_name: 'fin', name: 'recon', cron_expression: '0 9 * * *', message: 'm', enabled: true,
  timezone: 'UTC', description: null, created_at: '2026-10-01T00:00:00Z', updated_at: '2026-10-01T00:00:00Z',
  last_run_at: null, next_run_at: null, timeout_seconds: 900, model: null, ...over,
})
const analytics = (cost, unreported) => ({
  window_hours: 168, total_executions: 2, success_count: 2, failed_count: 0, cancelled_count: 0,
  success_rate: 1, duration_ms: { p50: 1, p95: 1, p99: 1 }, tool_calls: { top: [], total_calls: 0 },
  cost: { total: cost, unreported_count: unreported },
  timeline: [{ date: '2026-12-22', success: 2, failed: 0, cost, cost_unreported_count: unreported }],
})

async function flush() {
  for (let i = 0; i < 6; i++) { await nextTick(); await flushPromises() }
}
const serve = (answers) => {
  server.get = vi.fn(async (url) => {
    const hit = answers.find(([pattern]) => pattern.test(url))
    return { data: hit ? hit[1] : {} }
  })
}
const stubs = { 'router-link': true, ModelSelector: true, SkeletonLoader: true, LoadFailed: true }
const tileUnder = (w, label) => w.findAll('p').find((p) => p.text() === label).element.nextElementSibling.textContent.trim()

beforeEach(() => {
  setActivePinia(createPinia())
  localStorage.clear()
  globalThis.fetch = vi.fn(async () => { throw new Error('no stream in this spec') })
})

describe('Execution Details', () => {
  async function open(over) {
    serve([[/\/executions\/run-1$/, run(over)]])
    const w = mount(ExecutionDetail, { global: { stubs } })
    await flush()
    return w
  }

  it.each([
    ['no reported cost', { cost_unreported: true }, 'Not reported'],
    ['no reported cost yet', { cost_unreported: true, status: 'running', completed_at: null }, 'Not reported yet'],
    ['a reported zero', { cost: 0, cost_unreported: false }, '$0'],
    ['a reported cost', { cost: 0.04, cost_unreported: false }, '$0.04'],
    ['another runtime, no cost', {}, '$0'],
  ])('the cost of a run with %s', async (_, over, text) => {
    expect(tileUnder(await open(over), 'Cost')).toBe(text)
  })

  it.each([
    ['a known window', {}, '91.3K / 200.0K'],
    ['no known window', { context_used: 240000, context_max: null }, '240.0K'],
    ['nothing counted', { context_used: null, context_max: null }, '- / -'],
  ])('the context of a run with %s', async (_, over, text) => {
    expect(tileUnder(await open(over), 'Context')).toBe(text)
  })
})

describe('Schedules tab', () => {
  async function open(over, exec) {
    serve([
      [/\/schedules$/, [schedule(over)]],
      [/\/schedules\/s1\/executions\?limit=/, exec ? [exec] : []],
      [/feature-flags$/, { platform_default_model: PLATFORM_DEFAULT }],
    ])
    const w = mount(SchedulesPanel, {
      props: { agentName: 'fin', ownerTier: true },
      global: { stubs: { ...stubs, ScheduleAnalyticsCard: true } },
    })
    await flush()
    return w
  }
  const model = (w) => w.get('[data-testid="schedule-model"]')

  it.each([
    ["the agent's own model", { run_model: LEVEL, run_model_source: 'agent' }, LEVEL, `Model: ${LEVEL}`],
    ['a model not on record', { run_model: null, run_model_source: 'agent' }, 'agent default', 'Model: agent default'],
    ['its saved model', { model: 'ollama/x', run_model: 'ollama/x', run_model_source: 'schedule' }, 'ollama/x', 'Model: ollama/x'],
    ['a saved model the agent does not run', { model: 'claude-saved', run_model: LEVEL, run_model_source: 'agent' }, LEVEL,
      `Model: ${LEVEL}. This schedule was saved with claude-saved, which this agent does not run.`],
    ['another runtime, saved model', { model: 'claude-saved', run_model: null, run_model_source: null }, 'claude-saved', 'Model: claude-saved'],
    ['another runtime, no model', {}, `platform default (${PLATFORM_DEFAULT})`, 'Model: platform default'],
  ])('a schedule names %s', async (_, over, text, title) => {
    const w = await open(over)
    expect(model(w).text()).toBe(text)
    expect(model(w).attributes('title')).toBe(title)
  })

  async function openRun(over, exec) {
    const w = await open(over, exec)
    await w.findAll('button').find((b) => /execution history/i.test(b.text())).trigger('click')
    await flush()
    const listed = w.get('[data-testid="schedule-exec-row"]')
    const text = listed.text()
    await listed.trigger('click')
    return { w, listed: text, bar: listed.find('.h-full.rounded-full') }
  }

  it('a run shows its model and a healthy share of one window, and no $0', async () => {
    const { w, listed, bar } = await openRun({ run_model: LEVEL, run_model_source: 'agent' }, run({ cost_unreported: true }))
    expect(listed).toContain(LEVEL)
    expect(listed).toContain('46%')
    expect(listed).not.toContain('$')
    expect(bar.classes()).toContain('bg-status-success-500')
    expect(tileUnder(w, 'Cost')).toBe('Not reported')
    expect(tileUnder(w, 'Model')).toBe(LEVEL)
  })

  it('a run with no known window shows no percentage', async () => {
    const { listed, bar } = await openRun({ run_model_source: 'agent' }, run({ context_used: 240000, context_max: null }))
    expect(listed).not.toContain('%')
    expect(bar.exists()).toBe(false)
  })

  it.each([
    ['an OpenCode agent', { run_model_source: 'agent' }, 'Not recorded'],
    ['another runtime', {}, `platform default (${PLATFORM_DEFAULT})`],
  ])('a run that names no model, on %s', async (_, over, text) => {
    const { w } = await openRun(over, run({ model_used: null }))
    expect(tileUnder(w, 'Model')).toBe(text)
  })
})

describe('totals', () => {
  const CASES = [
    ['no run reported one', 0, 2, 'Not reported', '2 runs reported no cost'],
    ['one run reported none', 0, 1, 'Not reported', '1 run reported no cost'],
    ['some runs reported none', 0.4, 1, '$0.40', 'Leaves out 1 run that reported no cost'],
    ['every run reported a zero', 0, 0, '$0', undefined],
  ]

  it.each(CASES)('schedule analytics, %s', async (_, total, unreported, text, title) => {
    serve([[/\/analytics$/, analytics(total, unreported)]])
    const w = mount(ScheduleAnalyticsCard, { props: { agentName: 'fin', scheduleId: 's1' } })
    await flush()
    const cost = w.get('[data-testid="schedule-analytics-cost"]')
    expect(cost.text()).toBe(text)
    expect(cost.attributes('title')).toBe(title)
    const day = w.get('[title^="2026-12-22"]')
    const inDay = text === 'Not reported' ? 'cost not reported' : text
    expect(day.attributes('title')).toBe(`2026-12-22 • 2 ok / 0 fail • ${inDay}`)
    expect(day.text()).toContain(inDay)
  })

  it('the tooltip of a day opens towards the middle of the chart', async () => {
    const days = analytics(0, 1)
    days.timeline = ['20', '21', '22', '23'].map((d) => ({ ...days.timeline[0], date: `2026-12-${d}` }))
    serve([[/\/analytics$/, days]])
    const w = mount(ScheduleAnalyticsCard, { props: { agentName: 'fin', scheduleId: 's1' } })
    await flush()
    const sides = w.findAll('[title^="2026-12"] > div:first-child').map((t) => t.classes().find((c) => /^(left|right)-/.test(c)))
    expect(sides).toEqual(['left-0', 'left-0', 'right-0', 'right-0'])
  })

  it.each(CASES)('Operations, %s', async (_, total, unreported, text, title) => {
    serve([
      [/\/executions\/stats/, {
        total: 2, success_count: 2, failed_count: 0, running_count: 0, queued_count: 0, hours: 24,
        success_rate: 100, total_cost: total, cost_unreported_count: unreported,
        deleted_agent_count: 2, deleted_agent_cost: total, deleted_agent_cost_unreported_count: unreported }],
      [/./, []],
    ])
    const w = mount(ExecutionsPanel, { global: { stubs } })
    await flush()
    const cost = w.get('[data-testid="executions-total-cost"]')
    expect(cost.text()).toBe(text)
    expect(cost.attributes('title')).toBe(title)
    expect(w.text().replace(/\s+/g, ' ')).toContain(
      `(${text === 'Not reported' ? 'cost not reported' : text}) from deleted agents`)
  })

  it('Tasks tab: a run still going does not turn the total into words', async () => {
    const tasks = async (rows) => {
      serve([[/\/executions\?limit=/, rows], [/\/executions\/running$/, { executions: [] }]])
      const w = mount(TasksPanel, { props: { agentName: 'fin', agentStatus: 'running' }, global: { stubs } })
      await flush()
      const cost = w.get('[data-testid="tasks-total-cost"]')
      const seen = [cost.text(), cost.attributes('title')]
      w.unmount()
      return seen
    }
    const unknown = (id, status = 'success') => run({ id, status, cost_unreported: true })
    expect(await tasks([unknown('a'), unknown('b')])).toEqual(['Not reported', '2 runs reported no cost'])
    expect(await tasks([unknown('a'), run({ id: 'b', cost: 0.4 })]))
      .toEqual(['$0.40', 'Leaves out 1 run that reported no cost'])
    expect(await tasks([run({ id: 'a', cost: 0 }), unknown('b', 'running')])).toEqual(['$0', undefined])
    expect(await tasks([run({ id: 'a' })])).toEqual(['$0', undefined])   // another runtime
  })

  it.each([
    ['no run reported one', 0, 2, 'cost n/a'],
    ['some runs reported none', 0.4, 1, '$0.40'],
    ['another runtime, no cost', 0, 0, '$0'],
  ])('Grid tile, %s', async (_, total, unreported, text) => {
    useFleetGridStore().hydrate = vi.fn()
    serve([[/execution-stats$/, { agents: [{
      name: 'fin', task_count_24h: 2, success_count: 2, failed_count: 0, running_count: 0, success_rate: 100,
      total_cost: total, cost_unreported_count: unreported, last_execution_at: '2026-12-22T10:00:00Z' }] }]])
    await useNetworkStore().fetchExecutionStats()
    const w = mount(AgentTile, {
      props: { agent: { name: 'fin', status: 'running', created: '2026-12-01T09:00:00Z' }, now: Date.parse('2026-12-22T12:00:00Z') },
      global: { stubs: { AgentAvatar: true, RuntimeBadge: true, RunningStateToggle: true, AutonomyToggle: true,
        'router-link': true, ScanlineReveal: { template: '<div><slot /></div>' } } },
    })
    const line = w.get('.t-stats').text().split('·').map((part) => part.trim())
    expect(line.slice(0, 2)).toEqual(['2 tasks', text])
  })
})
