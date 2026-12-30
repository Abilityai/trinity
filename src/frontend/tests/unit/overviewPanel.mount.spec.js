// @vitest-environment jsdom
/**
 * Agent Detail → Overview, rebuilt (trinity-enterprise#1317) — MOUNTED.
 *
 * The page is judged first on the agent with nothing to show: zero runs, no
 * schedules, no declared metrics, no health checks. Every section must still
 * be there at its own footprint, with a dash for anything never measured and
 * an empty state that names what will appear. Then the active agent, the
 * failed read, and the agent switch.
 *
 * axios is mocked per URL; the store reads through `api.js`, an instance of
 * the same mock.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h, KeepAlive, nextTick } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

let routes = {}
let failing = new Set()

const match = (url) => Object.keys(routes).find((k) => url === k || url.endsWith(k))

vi.mock('axios', () => {
  const get = vi.fn(async (url, config) => {
    for (const suffix of failing) if (url.endsWith(suffix)) throw new Error('network down')
    const key = match(url)
    const body = key ? routes[key] : null
    return { data: typeof body === 'function' ? await body(config) : body }
  })
  const instance = { get, post: vi.fn(), interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } } }
  return { default: { ...instance, create: () => instance } }
})

import axios from 'axios'
import OverviewPanel from '../../src/components/OverviewPanel.vue'
import OverviewHealth from '../../src/components/overview/OverviewHealth.vue'
import OverviewMeasureTile from '../../src/components/overview/OverviewMeasureTile.vue'
import OverviewRecent from '../../src/components/overview/OverviewRecent.vue'
import { useAuthStore } from '../../src/stores/auth'
import { useAgentOverviewStore } from '../../src/stores/agentOverview'

const NAME = 'scout'
const day = (date, over = {}) => ({
  date, total: 0, success: 0, failed: 0, success_rate: null,
  duration_avg_ms: null, context_avg: null, context_pct_avg: null, by_type: {}, ...over,
})

const EMPTY_ANALYTICS = {
  window_hours: 168, total_executions: 0, success_count: 0, failed_count: 0, success_rate: 0,
  duration_ms: { avg: null, p95: null }, context_avg: null, context_pct_avg: null,
  by_type: [], buckets: [],
  timeline: ['2026-11-14', '2026-11-15', '2026-11-16', '2026-11-17', '2026-11-18', '2026-11-19', '2026-11-20'].map((d) => day(d)),
}

const BUSY_ANALYTICS = {
  window_hours: 168, total_executions: 21, success_count: 18, failed_count: 2, success_rate: 0.9,
  duration_ms: { avg: 134000, p95: 400000 }, context_avg: 76000, context_pct_avg: 38,
  by_type: [{ bucket: 'Chat/Tasks', total: 5 }, { bucket: 'Scheduled', total: 16 }], buckets: ['Chat/Tasks', 'Scheduled'],
  timeline: [
    day('2026-11-14', { total: 6, success: 6, success_rate: 1, duration_avg_ms: 100000, context_pct_avg: 30, by_type: { Scheduled: 4, 'Chat/Tasks': 2 } }),
    day('2026-11-15'),
    day('2026-11-16', { total: 8, success: 6, failed: 2, success_rate: 0.75, duration_avg_ms: 160000, context_pct_avg: 44, by_type: { Scheduled: 5, 'Chat/Tasks': 3 } }),
    day('2026-11-17', { total: 7, success: 6, success_rate: 1, duration_avg_ms: 140000, context_pct_avg: 40, by_type: { Scheduled: 7 } }),
  ],
}

// `/history/buckets` (#4686): dense hourly buckets over the last `hours`.
const H = 3600000
function week({ end = Date.now(), hours = 168, fill = () => null } = {}) {
  const start = end - hours * H
  const buckets = []
  for (let t = Math.floor(start / H) * H, i = 0; t <= end; t += H, i += 1) {
    buckets.push({ bucket_start: new Date(t).toISOString(), checks: 0, reachable: 0, latency_samples: 0, avg_latency_ms: null, ...(fill(i) || {}) })
  }
  return {
    agent_name: NAME, check_type: 'network', hours, bucket_seconds: 3600,
    window_start: new Date(start).toISOString(), window_end: new Date(end).toISOString(),
    checks: buckets.reduce((n, b) => n + b.checks, 0), buckets,
  }
}
const UP = { checks: 120, reachable: 120, latency_samples: 120, avg_latency_ms: 40 }

/** A brand-new agent: every read succeeds and has nothing in it. */
function newAgent() {
  return {
    '/analytics': EMPTY_ANALYTICS,
    '/schedules/analytics-summary': { window_hours: 168, schedule_count: 0, schedules: [] },
    '/schedules': [],
    '/api/executions/stats': { total: 0, hours: 0, running_count: 0, queued_count: 0 },
    '/api/executions': [],
    '/notifications/count': { pending_count: 0 },
    '/api/operator-queue': { items: [], count: 0, total: 0 },
    '/git/sync-state': { last_sync_status: 'never', consecutive_failures: 0, state: 'unknown' },
    '/history/buckets': week(),
    [`/api/monitoring/agents/${NAME}`]: { agent_name: NAME, aggregate_status: 'unknown' },
    '/metrics': { metrics: [] },
  }
}

function activeAgent() {
  const soon = new Date(Date.now() + 48 * 60000).toISOString()
  return {
    ...newAgent(),
    '/analytics': BUSY_ANALYTICS,
    '/schedules/analytics-summary': { schedules: [
      { schedule_id: 's1', name: 'morning-digest', command: '/digest', cron_expression: '0 9 * * 1-5', enabled: true, total_executions: 10, success_count: 9, failed_count: 1, avg_duration_ms: 112000 },
    ] },
    '/schedules': [{ id: 's1', name: 'morning-digest', enabled: true, next_run_at: soon }],
    '/api/executions/stats': { total: 21, hours: 0, running_count: 1, queued_count: 0 },
    '/api/executions': [
      { id: 'e1', status: 'running', message: 'Weekly pipeline review', started_at: new Date(Date.now() - 4 * 60000).toISOString(), triggered_by: 'schedule' },
      { id: 'e2', status: 'failed', message: 'Enrich contacts', started_at: new Date(Date.now() - 3 * 3600000).toISOString(), duration_ms: 48000, triggered_by: 'mcp' },
    ],
    '/history/buckets': week({ fill: () => UP }),
    [`/api/monitoring/agents/${NAME}`]: { agent_name: NAME, aggregate_status: 'healthy', uptime_percent_24h: 99.62, avg_latency_24h_ms: 41.7, docker: { restart_count: 0 } },
    '/metrics': { metrics: [
      { name: 'qualified', label: 'Qualified', type: 'counter', latest: { value: 128 } },
      { name: 'reply_rate', label: 'Reply rate', type: 'percentage', latest: { value: 31 } },
      { name: 'old', label: 'Old', type: 'counter', status: 'retired', latest: { value: 9 } },
    ] },
  }
}

// Every mount is unmounted after its test: the panel runs a 1s and a 30s timer.
const mounted = []
async function mountPanel(agent = { name: NAME, status: 'running', can_share: true }) {
  const wrapper = mount(OverviewPanel, {
    props: { agent },
    global: { stubs: { 'router-link': { template: '<a><slot /></a>' } } },
  })
  mounted.push(wrapper)
  await flushPromises()
  return wrapper
}

afterEach(() => {
  while (mounted.length) mounted.pop().unmount()
  vi.useRealTimers()
})

const t = (wrapper, id) => wrapper.find(`[data-testid="${id}"]`)

beforeEach(() => {
  setActivePinia(createPinia())
  axios.get.mockClear()
  routes = newAgent()
  failing = new Set()
})

describe('a new agent with nothing to show', () => {
  it('renders every section, at its footprint', async () => {
    const wrapper = await mountPanel()
    for (const id of [
      'overview-now', 'overview-activity', 'overview-recent',
      'overview-tile-finished', 'overview-tile-time-per-run', 'overview-tile-context-used',
      'overview-reported', 'overview-schedules', 'overview-health',
    ]) expect(t(wrapper, id).exists(), id).toBe(true)
  })

  it('draws ghost charts, not blank space and not data', async () => {
    const wrapper = await mountPanel()
    expect(t(wrapper, 'overview-activity-ghost').exists()).toBe(true)
    expect(t(wrapper, 'overview-activity-plot').exists()).toBe(false)
    expect(wrapper.findAll('[data-testid="overview-tile-ghost"]')).toHaveLength(3)
    expect(wrapper.findAll('[data-testid="overview-tile-line"]')).toHaveLength(0)
    expect(t(wrapper, 'overview-health-strip').findAll('i')).toHaveLength(28)
  })

  it('shows a dash for everything never measured, and never 0%', async () => {
    const wrapper = await mountPanel()
    expect(wrapper.findAll('[data-testid="overview-tile-value"]').map((n) => n.text())).toEqual(['—', '—', '—'])
    expect(t(wrapper, 'overview-health-uptime').text()).toBe('—')
    expect(t(wrapper, 'overview-sync').text()).toBe('Sync: —')
    expect(wrapper.text()).not.toMatch(/\b0%/)
  })

  it('every empty list says what will appear and offers one next step', async () => {
    const wrapper = await mountPanel()
    expect(t(wrapper, 'overview-now-state').text()).toBe('Idle, waiting for its first run')
    expect(t(wrapper, 'overview-now-next').text()).toContain('Nothing scheduled')
    expect(t(wrapper, 'overview-activity-readout').text()).toMatch(/Nothing has run yet/)
    expect(t(wrapper, 'overview-recent-empty').text()).toMatch(/No work yet.*Give it a first task/s)
    expect(t(wrapper, 'overview-schedules-empty').text()).toMatch(/No schedules yet.*Add a schedule/s)
    expect(t(wrapper, 'overview-reported-empty').text()).toMatch(/reports no numbers of its own yet/)
    expect(t(wrapper, 'overview-health-off').text()).toMatch(/No health checks recorded/)
  })

  it('has no attention chip and nothing that reads as an error', async () => {
    const wrapper = await mountPanel()
    expect(t(wrapper, 'needs-attention').exists()).toBe(false)
    expect(wrapper.text()).not.toMatch(/couldn't load/i)
  })

  it('the empty-state actions go where they say', async () => {
    const wrapper = await mountPanel()
    await t(wrapper, 'overview-recent-empty').find('button').trigger('click')
    await t(wrapper, 'overview-schedules-empty').find('button').trigger('click')
    await t(wrapper, 'overview-reported-empty').find('button').trigger('click')
    await t(wrapper, 'overview-new-task').trigger('click')
    expect(wrapper.emitted('navigate-tab').map(([tab]) => tab)).toEqual(['tasks', 'schedules', 'dashboard', 'tasks'])
  })

  it('a viewer who cannot declare metrics is not offered the door', async () => {
    const wrapper = await mountPanel({ name: NAME, status: 'running', can_share: false })
    expect(t(wrapper, 'overview-reported-empty').find('button').exists()).toBe(false)
  })

  it('a stopped new agent says so, and still has the whole page', async () => {
    const wrapper = await mountPanel({ name: NAME, status: 'stopped', can_share: true })
    expect(t(wrapper, 'overview-now-state').text()).toContain('Stopped')
    expect(t(wrapper, 'overview-activity-ghost').exists()).toBe(true)
  })
})

describe('the compatibility report', () => {
  it('is not on the Overview and is not read for it', async () => {
    routes = activeAgent()
    const wrapper = await mountPanel()
    expect(wrapper.text()).not.toMatch(/compatib/i)
    expect(axios.get.mock.calls.some(([url]) => url.includes('compatibility'))).toBe(false)
  })
})

describe('an active agent', () => {
  beforeEach(() => { routes = activeAgent() })

  it('says what it is doing and when it runs next', async () => {
    const wrapper = await mountPanel()
    expect(t(wrapper, 'overview-now-state').text()).toMatch(/^Working on “Weekly pipeline review” · 4m \d\ds$/)
    expect(t(wrapper, 'overview-now-next').text()).toMatch(/^in 4[78]m · morning-digest$/)
  })

  it('opens the running task from the Now row and a past one from the list', async () => {
    const wrapper = await mountPanel()
    await t(wrapper, 'overview-now-state').find('button').trigger('click')
    await wrapper.findAll('[data-testid="overview-recent-row"]')[1].trigger('click')
    expect(wrapper.emitted('open-task')).toEqual([['e1'], ['e2']])
  })

  it('a long multi-line prompt shows its first line, clamped, with the rest on hover', async () => {
    routes['/api/executions'] = [
      { id: 'p1', status: 'success', message: 'Review the Q4 pipeline\nYou are a careful analyst.\n- one\n- two', started_at: new Date(Date.now() - 60000).toISOString(), duration_ms: 9000, triggered_by: 'manual', schedule_id: '__manual__' },
      { id: 'p2', status: 'success', message: '/digest', started_at: new Date(Date.now() - 120000).toISOString(), duration_ms: 9000, triggered_by: 'schedule', schedule_id: 's1' },
    ]
    const wrapper = await mountPanel()
    const rows = wrapper.findAll('[data-testid="overview-recent-row"]')
    const title = rows[0].find('[data-testid="overview-recent-title"]')
    expect(title.text()).toBe('Review the Q4 pipeline')
    expect(title.classes()).toContain('line-clamp-2')
    expect(rows[0].attributes('title')).toBe('Review the Q4 pipeline You are a careful analyst. - one - two')
    expect(rows[1].find('[data-testid="overview-recent-title"]').text()).toBe('morning-digest')
    expect(rows[1].find('[data-testid="overview-recent-detail"]').text()).toBe('/digest')
  })

  it('charts runs per day, marks the failing day, and leaves the empty day without a dot', async () => {
    const wrapper = await mountPanel()
    expect(wrapper.findAll('[data-testid="overview-activity-col"]')).toHaveLength(4)
    expect(wrapper.findAll('[data-testid="overview-activity-dot"]')).toHaveLength(3)
    expect(wrapper.findAll('[data-testid="overview-activity-fail"]')).toHaveLength(1)
    const plot = t(wrapper, 'overview-activity-plot')
    expect(plot.findAll('path').every((p) => p.attributes('d'))).toBe(true)
    // what started them: one bar for the window, largest first, with counts
    expect(t(wrapper, 'overview-activity-split').findAll('i')).toHaveLength(2)
    expect(t(wrapper, 'overview-activity-sources').text()).toMatch(/Scheduled\s*16 · 76%\s*Chat\/Tasks\s*5 · 24%/)
    expect(t(wrapper, 'overview-activity-readout').text()).toMatch(/^21\s*runs · 2 failed · busiest Mon, Nov 16 \(8\)$/)
  })

  it('reads one day beside the guide on hover, and the summary line does not change', async () => {
    const wrapper = await mountPanel()
    const summary = t(wrapper, 'overview-activity-readout').text()
    await wrapper.findAll('[data-testid="overview-activity-col"]')[2].trigger('mouseenter')
    expect(t(wrapper, 'overview-activity-day').text()).toMatch(/^Mon, Nov 16\s*8 runs · 2 failed\s*3 Chat\/Tasks · 5 Scheduled$/)
    expect(t(wrapper, 'overview-activity-readout').text()).toBe(summary)
    await t(wrapper, 'overview-activity-plot').trigger('mouseleave')
    expect(t(wrapper, 'overview-activity-day').exists()).toBe(false)
  })

  it('the same reading is reachable from the keyboard', async () => {
    const wrapper = await mountPanel()
    const plot = t(wrapper, 'overview-activity-plot')
    const note = () => t(wrapper, 'overview-activity-day')
    expect(plot.attributes('tabindex')).toBe('0')
    await plot.trigger('keydown', { key: 'ArrowRight' })
    expect(note().text()).toMatch(/Sat, Nov 14\s*6 runs · none failed/)
    await plot.trigger('keydown', { key: 'ArrowRight' })
    expect(note().text()).toMatch(/^Sun, Nov 15\s*no runs$/)
    await plot.trigger('keydown', { key: 'End' })
    expect(note().text()).toMatch(/Tue, Nov 17/)
    await plot.trigger('keydown', { key: 'Escape' })
    expect(note().exists()).toBe(false)
    expect(t(wrapper, 'overview-activity-readout').text()).toMatch(/^21\s*runs/)
  })

  it('the tiles carry values, a denominator, and real lines', async () => {
    const wrapper = await mountPanel()
    expect(wrapper.findAll('[data-testid="overview-tile-value"]').map((n) => n.text())).toEqual(['90%', '2m 14s', '38%'])
    expect(t(wrapper, 'overview-tile-finished').find('[data-testid="overview-tile-sub"]').text()).toBe('18 of 20 runs')
    expect(wrapper.findAll('[data-testid="overview-tile-line"]')).toHaveLength(3)
    expect(wrapper.findAll('[data-testid="overview-tile-guide"]')).toHaveLength(1)
  })

  it('lists what the agent reports about itself, without retired metrics', async () => {
    const wrapper = await mountPanel()
    const tiles = wrapper.findAll('[data-testid="overview-reported-tile"]')
    expect(tiles.map((n) => n.text())).toEqual(['Qualified128', 'Reply rate31%'])
  })

  it('a schedule row states next run and outcome with its denominator', async () => {
    const wrapper = await mountPanel()
    const row = t(wrapper, 'overview-schedule-row')
    expect(row.text()).toMatch(/\/digest/)
    expect(row.text()).toMatch(/in 4[78]m/)
    expect(row.text()).toMatch(/9 of 10 finished in 7d/)
  })

  it('health shows the verdict, 24h figures and a strip over the whole week', async () => {
    const wrapper = await mountPanel()
    expect(t(wrapper, 'overview-health-verdict').text()).toBe('Healthy')
    expect(t(wrapper, 'overview-health-uptime').text()).toBe('99.6%')
    expect(t(wrapper, 'overview-health-latency').text()).toBe('42 ms')
    const strip = t(wrapper, 'overview-health-strip')
    expect(strip.findAll('i')).toHaveLength(28)
    expect(strip.attributes('aria-label')).toBe('Reachability over the last 7 days')
    expect(t(wrapper, 'overview-health').text()).toMatch(/7d ago\s*Now/)
  })

  it('switching the window refetches the charts without going back to loading', async () => {
    const wrapper = await mountPanel()
    let release
    const gate = new Promise((r) => { release = r })
    const first = routes['/analytics']
    routes['/analytics'] = (config) => (config?.params?.window === '30d' ? { ...first, total_executions: 77 } : first)
    const realGet = axios.get.getMockImplementation()
    axios.get.mockImplementation(async (url, config) => {
      if (url.endsWith('/analytics') && config?.params?.window === '30d') await gate
      return realGet(url, config)
    })
    const thirty = wrapper.findAll('[role="radio"]').find((b) => b.text() === '30d')
    await thirty.trigger('click')
    await flushPromises()
    // the 30d read is still out: the 7d chart is still on screen
    expect(t(wrapper, 'overview-activity-plot').exists()).toBe(true)
    expect(t(wrapper, 'overview-activity-readout').text()).toMatch(/^21\s*runs/)
    release()
    await flushPromises()
    expect(t(wrapper, 'overview-activity-readout').text()).toMatch(/^77\s*runs/)
    expect(axios.get.mock.calls.filter(([url, c]) => url.endsWith('/analytics') && c?.params?.window === '30d')).toHaveLength(1)
    axios.get.mockImplementation(realGet)
  })
})

describe('failed reads', () => {
  it('a failed read is a failed section, never the empty copy', async () => {
    failing = new Set(['/analytics', '/api/executions'])
    const wrapper = await mountPanel()
    expect(t(wrapper, 'overview-activity').text()).toMatch(/Couldn't load activity/)
    expect(t(wrapper, 'overview-activity-ghost').exists()).toBe(false)
    expect(t(wrapper, 'overview-recent').text()).toMatch(/Couldn't load recent work/)
    expect(t(wrapper, 'overview-recent-empty').exists()).toBe(false)
    expect(t(wrapper, 'overview-tile-finished').find('[data-testid="overview-tile-sub"]').text()).toBe("couldn't load")
    // the rest of the page is unaffected
    expect(t(wrapper, 'overview-schedules-empty').exists()).toBe(true)
  })

  it('retry reads the failed section again', async () => {
    failing = new Set(['/api/executions'])
    const wrapper = await mountPanel()
    failing = new Set()
    await t(wrapper, 'overview-recent').find('button').trigger('click')
    await flushPromises()
    expect(t(wrapper, 'overview-recent-empty').exists()).toBe(true)
  })

  it("switching agents never leaves the previous agent's figures on a section whose read failed (#3815)", async () => {
    routes = activeAgent()
    const wrapper = await mountPanel()
    expect(wrapper.text()).toContain('Weekly pipeline review')
    expect(wrapper.text()).toContain('99.6%')

    routes = newAgent()
    failing = new Set(['/analytics', '/api/executions', '/api/monitoring/agents/other', '/metrics', '/schedules/analytics-summary'])
    await wrapper.setProps({ agent: { name: 'other', status: 'running', can_share: true } })
    await flushPromises()
    const text = wrapper.text()
    for (const leaked of ['Weekly pipeline review', '99.6%', 'Qualified', '/digest', '18 of 20', '21']) {
      expect(text, leaked).not.toContain(leaked)
    }
    expect(t(wrapper, 'overview-recent').text()).toMatch(/Couldn't load recent work/)
    expect(t(wrapper, 'overview-health').text()).toMatch(/Couldn't load health/)
  })

  it('a refresh that fails keeps the data on screen', async () => {
    routes = activeAgent()
    const wrapper = await mountPanel()
    failing = new Set(['/analytics'])
    await wrapper.findAll('[role="radio"]').find((b) => b.text() === '14d').trigger('click')
    await flushPromises()
    expect(t(wrapper, 'overview-activity-plot').exists()).toBe(true)
    expect(t(wrapper, 'overview-activity-stale').exists()).toBe(true)
    // the numbers are still 7d's, so nothing on the page may say 14d
    const checked = wrapper.findAll('[role="radio"]').find((b) => b.attributes('aria-checked') === 'true')
    expect(checked.text()).toBe('7d')
    expect(t(wrapper, 'overview-tile-finished').text()).toContain('7d')
    expect(t(wrapper, 'overview-schedule-row').text()).toMatch(/finished in 7d/)
  })
})

describe('responses that arrive out of order', () => {
  it("a slow answer for a window the user has left never lands under the new window's label", async () => {
    routes = activeAgent()
    const wrapper = await mountPanel()
    const base = routes['/analytics']
    let release30
    const gate30 = new Promise((r) => { release30 = r })
    const realGet = axios.get.getMockImplementation()
    axios.get.mockImplementation(async (url, config) => {
      const win = config?.params?.window
      if (url.endsWith('/analytics') && win === '30d') { await gate30; return { data: { ...base, total_executions: 3000 } } }
      if (url.endsWith('/analytics') && win === '14d') return { data: { ...base, total_executions: 1400 } }
      return realGet(url, config)
    })
    const pick = (label) => wrapper.findAll('[role="radio"]').find((b) => b.text() === label).trigger('click')
    await pick('30d')
    await pick('14d')
    await flushPromises()
    expect(t(wrapper, 'overview-activity-readout').text()).toMatch(/^1400\s*runs/)
    release30() // 30d answers last
    await flushPromises()
    expect(t(wrapper, 'overview-activity-readout').text()).toMatch(/^1400\s*runs/)
    expect(t(wrapper, 'overview-tile-finished').text()).toContain('14d')
    axios.get.mockImplementation(realGet)
  })
})

describe('a brand-new agent versus a quiet window', () => {
  it('an agent with past work and nothing in this window is not told it never ran', async () => {
    routes['/api/executions'] = [{ id: 'old', status: 'success', message: 'Earlier', started_at: new Date(Date.now() - 20 * 86400000).toISOString(), duration_ms: 1000, triggered_by: 'manual' }]
    routes['/api/executions/stats'] = { total: 1, hours: 0, running_count: 0, queued_count: 0 }
    const wrapper = await mountPanel()
    expect(t(wrapper, 'overview-activity-ghost').exists()).toBe(true)
    expect(t(wrapper, 'overview-activity-readout').text()).toMatch(/No runs in this window/)
    expect(wrapper.text()).not.toMatch(/Nothing has run yet|after the first run|first run/)
  })
})

// #5125. The two run routes answer the last 24 hours when no `hours` is sent,
// and on an agent the viewer does not own the list is the viewer's own rows.
// These mocks answer the same way, so a read that forgets its window is seen.
describe('has this agent ever run (#5125)', () => {
  const FIRST_RUN = /first run|Nothing has run yet|No work yet|first task/i
  const HOUR = 3600000
  const started = Date.now() - 21 * 24 * HOUR - 2 * HOUR
  const OLD_RUN = {
    id: 'old', status: 'success', message: 'Quarterly review', triggered_by: 'manual',
    started_at: new Date(started).toISOString(), completed_at: new Date(started + 90000).toISOString(), duration_ms: 90000,
  }
  /** The list: `rows` for all time, nothing for the route's default day. */
  const listed = (rows) => (config) => (config?.params?.hours === 0 ? rows : [])
  /** The count: `total` for all time, zero for the route's default day; it echoes its window. */
  const counted = (total) => (config) => {
    const hours = config?.params?.hours ?? 24
    return { total: hours === 0 ? total : 0, hours, running_count: 0, queued_count: 0 }
  }
  const OWNER = { name: NAME, status: 'running', can_share: true, is_owner: true, is_shared: false }
  const SHARED = { name: NAME, status: 'running', can_share: false, is_shared: true }
  // What an empty list says while nothing can tell whether the agent has run.
  const UNKNOWN = /^No runs to show\s*Runs on this agent are listed here\.$/
  const nowText = (wrapper) => t(wrapper, 'overview-now-state').text().replace(/\s+/g, ' ')
  const tileSubs = (wrapper) => wrapper.findAll('[data-testid="overview-tile-sub"]').map((n) => n.text())
  const busy = (wrapper) => t(wrapper, 'overview-recent').find('[aria-busy="true"]').exists()

  it('an agent whose last run is weeks old lists it and says when it last ran', async () => {
    routes['/api/executions'] = listed([OLD_RUN])
    routes['/api/executions/stats'] = counted(72)
    const wrapper = await mountPanel()
    const rows = wrapper.findAll('[data-testid="overview-recent-row"]')
    expect(rows).toHaveLength(1)
    expect(rows[0].text()).toMatch(/Quarterly review\s*21d ago · 1m 30s/)
    expect(nowText(wrapper)).toBe('Idle · last ran 21d ago')
    expect(t(wrapper, 'overview-activity-readout').text()).toMatch(/No runs in this window\./)
    expect(tileSubs(wrapper)).toEqual(Array(3).fill('no runs in this window'))
    expect(wrapper.text()).not.toMatch(FIRST_RUN)
  })

  it('an agent with no runs keeps the first-run wording', async () => {
    routes['/api/executions'] = listed([])
    routes['/api/executions/stats'] = counted(0)
    const wrapper = await mountPanel()
    expect(nowText(wrapper)).toBe('Idle, waiting for its first run')
    expect(t(wrapper, 'overview-activity-readout').text()).toMatch(/Nothing has run yet\. Runs will chart here by day\./)
    expect(tileSubs(wrapper)).toEqual(Array(3).fill('after the first run'))
    expect(t(wrapper, 'overview-recent-empty').text()).toMatch(/^No work yet.*Give it a first task$/s)
  })

  it('an agent that has run, with no runs of this viewer, is not told it never ran', async () => {
    routes['/api/executions'] = listed([]) // the viewer's own rows: none
    routes['/api/executions/stats'] = counted(72) // every run on the agent
    const wrapper = await mountPanel(SHARED)
    const empty = t(wrapper, 'overview-recent-empty')
    expect(empty.text()).toMatch(/^No runs of yours yet\s*Runs you start on this agent are listed here\.$/)
    expect(empty.find('button').exists()).toBe(false)
    expect(nowText(wrapper)).toBe('Idle')
    expect(t(wrapper, 'overview-activity-readout').text()).toMatch(/No runs in this window\./)
    expect(tileSubs(wrapper)).toEqual(Array(3).fill('no runs in this window'))
    expect(wrapper.text()).not.toMatch(FIRST_RUN)
  })

  it('a person the agent is shared with is not told when it last ran from their own runs', async () => {
    routes['/api/executions'] = listed([OLD_RUN])
    routes['/api/executions/stats'] = counted(72)
    const wrapper = await mountPanel(SHARED)
    expect(wrapper.findAll('[data-testid="overview-recent-row"]')).toHaveLength(1)
    expect(nowText(wrapper)).toBe('Idle')
  })

  it('while the count is still out, the list waits and nothing claims a first run', async () => {
    let release
    const gate = new Promise((r) => { release = r })
    const realGet = axios.get.getMockImplementation()
    axios.get.mockImplementation(async (url, config) => {
      if (url === '/api/executions/stats') await gate
      return realGet(url, config)
    })
    try {
      const wrapper = await mountPanel() // every other read has landed, the list empty
      expect(busy(wrapper)).toBe(true)
      expect(t(wrapper, 'overview-recent-empty').exists()).toBe(false)
      expect(nowText(wrapper)).toBe('Idle')
      expect(t(wrapper, 'overview-activity-readout').text()).toMatch(/No runs in this window\./)
      expect(wrapper.text()).not.toMatch(FIRST_RUN)
      release()
      await flushPromises()
      expect(busy(wrapper)).toBe(false)
      expect(nowText(wrapper)).toBe('Idle, waiting for its first run')
      expect(t(wrapper, 'overview-recent-empty').text()).toMatch(/^No work yet/)
    } finally {
      release()
      axios.get.mockImplementation(realGet)
    }
  })

  // The count could not be read and the list is empty: nothing says whether the
  // agent has run, so the card claims neither "never" nor "none of yours". An
  // owner's list is every run on the agent, so "of yours" would misdescribe it.
  it('an owner whose count could not be read is told only that there is nothing to show', async () => {
    failing = new Set(['/api/executions/stats'])
    const wrapper = await mountPanel(OWNER)
    expect(busy(wrapper)).toBe(false)
    const empty = t(wrapper, 'overview-recent-empty')
    expect(empty.text()).toMatch(UNKNOWN)
    expect(empty.find('button').exists()).toBe(false)
    expect(nowText(wrapper)).toBe('Idle')
    expect(t(wrapper, 'overview-activity-readout').text()).toMatch(/No runs in this window\./)
    expect(tileSubs(wrapper)).toEqual(Array(3).fill('no runs in this window'))
    expect(wrapper.text()).not.toMatch(FIRST_RUN)
    expect(wrapper.text()).not.toMatch(/of yours/)
  })

  it('a person the agent is shared with reads the same line when the count could not be read', async () => {
    failing = new Set(['/api/executions/stats'])
    const wrapper = await mountPanel(SHARED)
    expect(busy(wrapper)).toBe(false)
    const empty = t(wrapper, 'overview-recent-empty')
    expect(empty.text()).toMatch(UNKNOWN)
    expect(empty.find('button').exists()).toBe(false)
    expect(nowText(wrapper)).toBe('Idle')
    expect(wrapper.text()).not.toMatch(FIRST_RUN)
    expect(wrapper.text()).not.toMatch(/of yours/)
  })

  it('a zero counted over another window is unknown, not "never ran"', async () => {
    routes['/api/executions/stats'] = { total: 0, hours: 24, running_count: 0, queued_count: 0 }
    const wrapper = await mountPanel()
    expect(busy(wrapper)).toBe(false)
    expect(t(wrapper, 'overview-recent-empty').text()).toMatch(UNKNOWN)
    expect(wrapper.text()).not.toMatch(FIRST_RUN)
  })

  it('once the count is read, the unknown line gives way to what is known', async () => {
    failing = new Set(['/api/executions/stats'])
    routes['/api/executions/stats'] = counted(72)
    const wrapper = await mountPanel(SHARED)
    expect(t(wrapper, 'overview-recent-empty').text()).toMatch(UNKNOWN)
    failing = new Set()
    await useAgentOverviewStore().refreshLive()
    await flushPromises()
    expect(t(wrapper, 'overview-recent-empty').text()).toMatch(/^No runs of yours yet\s*Runs you start on this agent are listed here\.$/)
  })

  it('a count refresh that fails keeps the last answer', async () => {
    const wrapper = await mountPanel()
    expect(nowText(wrapper)).toBe('Idle, waiting for its first run')
    failing = new Set(['/api/executions/stats'])
    await useAgentOverviewStore().refreshLive()
    await flushPromises()
    expect(nowText(wrapper)).toBe('Idle, waiting for its first run')
    expect(t(wrapper, 'overview-recent-empty').text()).toMatch(/^No work yet/)
  })

  it("someone else's first run changes the words on the next refresh, with no skeleton", async () => {
    const wrapper = await mountPanel(SHARED)
    expect(t(wrapper, 'overview-recent-empty').text()).toMatch(/^No work yet/)
    routes['/api/executions/stats'] = { total: 1, hours: 0, running_count: 0, queued_count: 0 }
    await useAgentOverviewStore().refreshLive()
    await flushPromises()
    expect(busy(wrapper)).toBe(false)
    expect(t(wrapper, 'overview-recent-empty').text()).toMatch(/^No runs of yours yet/)
    expect(wrapper.text()).not.toMatch(FIRST_RUN)
  })

  it('switching from an agent that never ran to one whose count cannot be read carries nothing over', async () => {
    const wrapper = await mountPanel()
    expect(wrapper.text()).toMatch(/waiting for its first run/)
    failing = new Set(['/api/executions/stats'])
    await wrapper.setProps({ agent: { name: 'other', status: 'running', can_share: true } })
    await flushPromises()
    expect(wrapper.text()).not.toMatch(FIRST_RUN)
  })
})

describe('inside the cached agent page', () => {
  it('stops polling when the page is put away and resumes when it comes back', async () => {
    vi.useFakeTimers()
    routes = activeAgent()
    const Page = defineComponent({ name: 'Page', setup: () => () => h(OverviewPanel, { agent: { name: NAME, status: 'running' } }) })
    const Elsewhere = defineComponent({ name: 'Elsewhere', setup: () => () => h('div') })
    const Host = defineComponent({
      props: { on: { type: Boolean, default: true } },
      setup: (props) => () => h(KeepAlive, null, () => h(props.on ? Page : Elsewhere)),
    })
    const wrapper = mount(Host, { global: { stubs: { 'router-link': { template: '<a><slot /></a>' } } } })
    mounted.push(wrapper)
    await flushPromises()
    const polls = () => axios.get.mock.calls.filter(([url]) => url === '/api/executions/stats').length
    expect(polls()).toBe(1)
    await vi.advanceTimersByTimeAsync(30000)
    expect(polls()).toBe(2)

    await wrapper.setProps({ on: false }) // the agent page is cached, not destroyed
    await vi.advanceTimersByTimeAsync(90000)
    expect(polls()).toBe(2)

    await wrapper.setProps({ on: true })
    await nextTick()
    await flushPromises()
    expect(polls()).toBe(3) // refreshed on return
    await vi.advanceTimersByTimeAsync(30000)
    expect(polls()).toBe(4) // and polling again
    const before = t(wrapper, 'overview-now-state').text()
    await vi.advanceTimersByTimeAsync(5000)
    expect(t(wrapper, 'overview-now-state').text()).not.toBe(before) // the clock is running
  })
})

describe('the week-long health strip (#4686)', () => {
  const bucketReads = () => axios.get.mock.calls.filter(([url]) => url.endsWith('/history/buckets'))
  const drawn = (wrapper) => t(wrapper, 'overview-health-strip').findAll('i').filter((i) => i.classes().includes('bg-status-success-500/80')).length

  it('re-reads an aged week on a live tick and keeps the strip up while it does', async () => {
    vi.useFakeTimers()
    routes = activeAgent()
    const wrapper = await mountPanel()
    expect(drawn(wrapper)).toBe(28)
    await vi.advanceTimersByTimeAsync(10 * 60000) // received 10 min ago: not yet aged
    expect(bucketReads()).toHaveLength(1)

    let land
    routes['/history/buckets'] = () => new Promise((resolve) => { land = () => resolve(week({ fill: () => UP })) })
    try {
      await vi.advanceTimersByTimeAsync(30000)
      expect(bucketReads()).toHaveLength(2)
      expect(drawn(wrapper)).toBe(28) // in flight: the old week stays on screen
    } finally {
      // Always let the read land: api.js shares an in-flight GET, so a read
      // left pending would be handed to the next test.
      land?.()
      await flushPromises()
    }
    expect(drawn(wrapper)).toBe(28)
  })

  it('a browser clock ahead of the server does not re-read the week on every tick', async () => {
    vi.useFakeTimers()
    routes = activeAgent()
    // The server's clock is 15 minutes behind this browser's.
    routes['/history/buckets'] = week({ end: Date.now() - 15 * 60000, fill: () => UP })
    const wrapper = await mountPanel()
    await vi.advanceTimersByTimeAsync(5 * 30000)
    expect(bucketReads()).toHaveLength(1)
    await vi.advanceTimersByTimeAsync(8 * 60000) // 10.5 min since it arrived
    expect(bucketReads()).toHaveLength(2)
    expect(drawn(wrapper)).toBe(28)
  })

  it('a fresh week is not re-read on every tick', async () => {
    vi.useFakeTimers()
    routes = activeAgent()
    const wrapper = await mountPanel()
    await vi.advanceTimersByTimeAsync(30000)
    expect(bucketReads()).toHaveLength(1)
    expect(drawn(wrapper)).toBe(28)
  })

  // #5429: only a success used to restart the ten minutes, so one failed re-read
  // was followed by another week-long read on every 30 s tick.
  it.each([
    ['in step with the server', 0],
    ['30 days ahead of the server', 30 * 24 * H],
  ])('a failed re-read waits before the next one, with the browser clock %s', async (_, ahead) => {
    vi.useFakeTimers({ now: new Date('2026-11-20T09:40:00Z') })
    routes = activeAgent()
    routes['/history/buckets'] = () => week({ end: Date.now() - ahead, fill: () => UP })
    const wrapper = await mountPanel()
    failing = new Set(['/history/buckets'])
    await vi.advanceTimersByTimeAsync(10.5 * 60000) // aged: re-read, and it fails
    expect(bucketReads()).toHaveLength(2)

    await vi.advanceTimersByTimeAsync(30000) // the next tick
    expect(bucketReads()).toHaveLength(2)
    await vi.advanceTimersByTimeAsync(9 * 60000) // 9.5 min after the failure
    expect(bucketReads()).toHaveLength(2)
    expect(drawn(wrapper)).toBe(28) // the last good week is still up
    expect(t(wrapper, 'overview-health-history-failed').exists()).toBe(false)

    await vi.advanceTimersByTimeAsync(60000) // 10.5 min: asked again, fails again
    expect(bucketReads()).toHaveLength(3)
    failing = new Set()
    await vi.advanceTimersByTimeAsync(9.5 * 60000)
    expect(bucketReads()).toHaveLength(3) // every failure waits, not only the first
    await vi.advanceTimersByTimeAsync(60000)
    expect(bucketReads()).toHaveLength(4) // and the reads go on once it answers
    expect(useAgentOverviewStore().sources.history.error).toBe(null)
  })

  it("a first load that failed is left to the section's own retry, which does not wait", async () => {
    vi.useFakeTimers()
    routes = activeAgent()
    failing = new Set([`/api/monitoring/agents/${NAME}`, '/history/buckets'])
    const wrapper = await mountPanel()
    await vi.advanceTimersByTimeAsync(11 * 60000)
    expect(bucketReads()).toHaveLength(1) // no tick asks for a week never shown
    failing = new Set()
    await t(wrapper, 'overview-health').find('button').trigger('click')
    await flushPromises()
    expect(bucketReads()).toHaveLength(2)
    expect(drawn(wrapper)).toBe(28)
  })
})

describe('how many checks the 24h figures come from, while monitoring is off (#4893)', () => {
  const health = (monitoring_enabled) => ({
    agent_name: NAME, aggregate_status: 'healthy', monitoring_enabled, uptime_percent_24h: 100, avg_latency_24h_ms: 40,
    checks_24h: 2, latency_samples_24h: 2, last_check_at: new Date(Date.now() - 2 * H).toISOString(),
  })

  it('the count comes with the health read, not from the week', async () => {
    routes = { ...activeAgent(), [`/api/monitoring/agents/${NAME}`]: health(false) }
    const wrapper = await mountPanel()
    expect(t(wrapper, 'overview-health').text()).toContain('reachable · 2 checks in the last 24h')
  })

  // The panel's half of `e2e/agent-detail-request-dedupe.spec.js`, with its rule:
  // a route is one endpoint whatever its query, except the operator queue's.
  it.each([['off', false], ['on', true]])('one mount reads no endpoint twice while monitoring is %s', async (_, enabled) => {
    routes = { ...activeAgent(), [`/api/monitoring/agents/${NAME}`]: health(enabled) }
    await mountPanel()
    const reads = axios.get.mock.calls.map(([url, config]) => (url === '/api/operator-queue' ? url + JSON.stringify(config.params) : url))
    expect(reads).toContain(`/api/monitoring/agents/${NAME}/history/buckets`)
    expect(reads.filter((url, i) => reads.indexOf(url) !== i)).toEqual([])
  })
})

describe('sections on their own', () => {
  it('health: an admin is offered the switch, anyone else is told who has it', async () => {
    const base = { state: 'ready', health: null, historyLoaded: true, buckets: null, sync: null }
    const stubs = { 'router-link': { template: '<a data-testid="turn-on"><slot /></a>' } }
    const admin = mount(OverviewHealth, { props: { ...base, isAdmin: true }, global: { stubs } })
    expect(t(admin, 'turn-on').text()).toBe('Turn monitoring on in Operations')
    const member = mount(OverviewHealth, { props: { ...base, isAdmin: false }, global: { stubs } })
    expect(t(member, 'turn-on').exists()).toBe(false)
    expect(t(member, 'overview-health-off').text()).toMatch(/An admin can turn monitoring on/)
  })

  it('health: a current reading with no history yet is not "no health checks"', () => {
    const wrapper = mount(OverviewHealth, {
      props: { state: 'ready', historyLoaded: true, buckets: null, sync: null, health: { aggregate_status: 'healthy', uptime_percent_24h: 100, avg_latency_24h_ms: 17 } },
      global: { stubs: { 'router-link': true } },
    })
    expect(t(wrapper, 'overview-health-uptime').text()).toBe('100%')
    expect(t(wrapper, 'overview-health-off').exists()).toBe(false)
  })

  it('health: alarm states are shown beside the verdict', () => {
    const wrapper = mount(OverviewHealth, {
      props: {
        state: 'ready', historyLoaded: true, buckets: null, sync: null,
        health: { aggregate_status: 'unhealthy', circuit_breaker: { open: true }, docker: { oom_killed: true, restart_count: 3 } },
      },
      global: { stubs: { 'router-link': true } },
    })
    expect(t(wrapper, 'overview-health-verdict').text()).toBe('Unhealthy')
    expect(wrapper.text()).toMatch(/Circuit open/)
    expect(wrapper.text()).toMatch(/Out of memory/)
  })

  it('health: a history read that failed does not claim there are no checks', () => {
    const wrapper = mount(OverviewHealth, {
      props: { state: 'ready', health: null, historyLoaded: false, historyFailed: true, buckets: null, sync: null },
      global: { stubs: { 'router-link': true } },
    })
    expect(t(wrapper, 'overview-health-off').exists()).toBe(false)
    expect(t(wrapper, 'overview-health-history-failed').exists()).toBe(true)
  })

  // #5125. `ran` is a Boolean prop, and Vue turns an absent Boolean into false:
  // the card must default to "unknown", never to the first-run face.
  it('recent: an empty list picks its words from what is known, and claims nothing by default', () => {
    const face = (props) => t(mount(OverviewRecent, { props: { state: 'empty', ...props } }), 'overview-recent-empty')
    expect(face({}).text()).toMatch(/^No runs to show\s*Runs on this agent are listed here\.$/)
    expect(face({ ran: null }).text()).toMatch(/^No runs to show/)
    expect(face({}).find('button').exists()).toBe(false)
    expect(face({ ran: true }).text()).toMatch(/^No runs of yours yet\s*Runs you start on this agent are listed here\.$/)
    expect(face({ ran: true }).find('button').exists()).toBe(false)
    expect(face({ ran: false }).text()).toMatch(/^No work yet.*Give it a first task$/s)
  })

  it('tile: nothing is drawn in the chart zone while the first read is out', () => {
    const wrapper = mount(OverviewMeasureTile, { props: { state: 'loading', label: 'Finished', value: '90%', series: [1, 2] } })
    expect(t(wrapper, 'overview-tile-value').text()).toBe('—')
    expect(t(wrapper, 'overview-tile-line').exists()).toBe(false)
    expect(t(wrapper, 'overview-tile-ghost').exists()).toBe(false)
  })
})

it('reads through the store once per source on open, and admins are read from the auth store', async () => {
  routes = activeAgent()
  const auth = useAuthStore()
  auth.user = { role: 'admin' }
  routes['/history/buckets'] = week()
  routes[`/api/monitoring/agents/${NAME}`] = { agent_name: NAME, aggregate_status: 'unknown' }
  const wrapper = await mountPanel()
  const count = (suffix) => axios.get.mock.calls.filter(([url]) => url.endsWith(suffix)).length
  for (const suffix of ['/analytics', '/schedules/analytics-summary', '/schedules', '/api/executions', '/api/executions/stats', '/history/buckets', '/git/sync-state', '/metrics']) {
    expect(count(suffix), suffix).toBe(1)
  }
  const [, history] = axios.get.mock.calls.find(([url]) => url.endsWith('/history/buckets'))
  expect(history.params).toEqual({ hours: 168 })
  expect(t(wrapper, 'overview-health-off').text()).toMatch(/Turn monitoring on in Operations/)
})
