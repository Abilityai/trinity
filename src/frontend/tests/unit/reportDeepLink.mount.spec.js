// @vitest-environment jsdom
/**
 * Report deep links: `/agents/:name?tab=reports&report=<id>` and
 * `/operations?tab=reports&report=<id>` open THAT report.
 *
 * A link from outside Trinity (a chat card, an email) has to land on the one
 * report it names: expanded, scrolled to and highlighted. A report outside the
 * list's default window (older than 7 days, past the first page) is fetched by
 * id and pinned on top; an id that does not resolve gets a one-line note
 * instead of a guess. MOUNTED: the stores are real, the API is an in-memory
 * route table, the renderer is stubbed.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { shallowMount, flushPromises, RouterLinkStub } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { reactive, nextTick } from 'vue'

const route = reactive({ query: {} })
vi.mock('vue-router', () => ({
  useRoute: () => route,
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
}))
vi.mock('@/api', () => ({ default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() } }))
vi.mock('@/stores/agents', () => ({
  useAgentsStore: () => ({ agents: [{ name: 'ops-a' }], fetchAgents: vi.fn(), agentRefForSlug: (n) => ({ name: n }) }),
}))

import api from '@/api'
import ReportsPanel from '@/components/ReportsPanel.vue'
import ReportsPanelFleet from '@/components/ReportsPanelFleet.vue'
import { useReportsStore, useFleetReportsStore } from '@/stores/reports'
import { reportDeepLinkId, agentReportPath } from '@/utils/reportDeepLink'

const summary = (id, agent = 'ops-a', extra = {}) => ({
  id, agent_name: agent, report_type: 'ops.daily_health', title: 'Report ' + id,
  display_hint: 'markdown', schema_version: 1, created_at: '2026-12-01 10:00:00', ...extra,
})
const LISTED = [summary('r-1'), summary('r-2'), summary('r-3')]
// Older than the 7-day window: not in the list, still readable by id.
const OLD = { ...summary('r-old'), user_id: 1, payload: { markdown: '# old' } }
const OTHER_AGENT = { ...summary('r-elsewhere', 'ops-b'), user_id: 1, payload: { markdown: 'x' } }

function routeTable(url) {
  if (url === '/api/agents/ops-a/reports' || url === '/api/reports') return Promise.resolve({ data: LISTED })
  if (url === '/api/reports/stats') return Promise.resolve({ data: { total: 3, by_type: {}, agents: 1 } })
  const m = /^\/api\/reports\/([^/]+)$/.exec(url)
  if (m) {
    const id = decodeURIComponent(m[1])
    const found = [...LISTED.map((s) => ({ ...s, user_id: 1, payload: { markdown: s.id } })), OLD, OTHER_AGENT]
      .find((r) => r.id === id)
    if (found) return Promise.resolve({ data: found })
  }
  return Promise.reject(Object.assign(new Error('404'), { response: { status: 404, data: { detail: 'Report not found' } } }))
}

let wrapper
let scrolled

async function mountPanel(Component, query, props = {}) {
  route.query = query
  setActivePinia(createPinia())
  wrapper = shallowMount(Component, { attachTo: document.body, props, global: { stubs: { RouterLink: RouterLinkStub } } })
  await flushPromises()
  await flushPromises()
  await nextTick()
  return wrapper
}
const card = (id) => wrapper.find(`[data-report-id="${id}"]`)
const note = () => wrapper.find('[data-testid="report-deeplink-note"]')

beforeEach(() => {
  vi.clearAllMocks()
  api.get.mockImplementation(routeTable)
  scrolled = []
  Element.prototype.scrollIntoView = function () { scrolled.push(this.getAttribute('data-report-id')) }
})
afterEach(() => { wrapper?.unmount(); wrapper = null })

describe('reportDeepLinkId / agentReportPath', () => {
  it('reads one non-empty string id from the query', () => {
    expect(reportDeepLinkId({ report: 'cac4ec11-9e16-4828-b1bc-4c98435b6c0c' })).toBe('cac4ec11-9e16-4828-b1bc-4c98435b6c0c')
    expect(reportDeepLinkId({ report: '  r-1 ' })).toBe('r-1')
    expect(reportDeepLinkId({})).toBe('')
    expect(reportDeepLinkId({ report: '' })).toBe('')
    expect(reportDeepLinkId({ report: ['a', 'b'] })).toBe('')
    expect(reportDeepLinkId(undefined)).toBe('')
  })

  it('builds the agent Reports-tab link for one report, encoded', () => {
    expect(agentReportPath('ops-a', 'r-1')).toBe('/agents/ops-a?tab=reports&report=r-1')
    expect(agentReportPath('a b', 'x/y')).toBe('/agents/a%20b?tab=reports&report=x%2Fy')
  })
})

describe('Agent Reports tab — ?report= deep link', () => {
  it('expands, scrolls to, focuses and highlights the linked report, not the first one', async () => {
    await mountPanel(ReportsPanel, { tab: 'reports', report: 'r-2' }, { agentName: 'ops-a' })
    const store = useReportsStore()
    expect(store.expandedId).toBe('r-2')
    expect(scrolled).toEqual(['r-2'])
    expect(document.activeElement?.getAttribute('data-report-id')).toBe('r-2')
    expect(card('r-2').attributes('data-deeplinked')).toBe('true')
    expect(card('r-1').attributes('data-deeplinked')).toBeUndefined()
    expect(api.get).toHaveBeenCalledWith('/api/reports/r-2')
    expect(note().exists()).toBe(false)
  })

  it('a report outside the list window is fetched by id and pinned on top', async () => {
    await mountPanel(ReportsPanel, { tab: 'reports', report: 'r-old' }, { agentName: 'ops-a' })
    const store = useReportsStore()
    expect(store.reports[0].id).toBe('r-old')
    expect(store.reports[0].payload).toBeUndefined() // the list holds summaries only
    expect(store.expandedId).toBe('r-old')
    expect(store.payloads['r-old'].payload).toEqual({ markdown: '# old' })
    expect(card('r-old').attributes('data-deeplinked')).toBe('true')
    expect(scrolled).toEqual(['r-old'])
  })

  it('the pinned report survives a list refresh (a new report arriving)', async () => {
    await mountPanel(ReportsPanel, { tab: 'reports', report: 'r-old' }, { agentName: 'ops-a' })
    const store = useReportsStore()
    await store.fetchReports()
    expect(store.reports.map((r) => r.id)).toEqual(['r-old', 'r-1', 'r-2', 'r-3'])
    expect(store.expandedId).toBe('r-old')
  })

  it('an unknown id shows a "report not found" note and opens nothing', async () => {
    await mountPanel(ReportsPanel, { tab: 'reports', report: 'nope-404' }, { agentName: 'ops-a' })
    const store = useReportsStore()
    expect(note().text()).toMatch(/Report not found/)
    expect(store.expandedId).toBe(null)
    expect(scrolled).toEqual([])
    expect(store.reports.map((r) => r.id)).toEqual(['r-1', 'r-2', 'r-3'])
  })

  it("another agent's report is not shown on this agent's tab", async () => {
    await mountPanel(ReportsPanel, { tab: 'reports', report: 'r-elsewhere' }, { agentName: 'ops-a' })
    const store = useReportsStore()
    expect(note().text()).toMatch(/Report not found/)
    expect(store.expandedId).toBe(null)
    expect(store.reports.some((r) => r.id === 'r-elsewhere')).toBe(false)
  })

  it('a changed ?report= on the open tab moves to the new report', async () => {
    await mountPanel(ReportsPanel, { tab: 'reports', report: 'r-1' }, { agentName: 'ops-a' })
    route.query = { tab: 'reports', report: 'r-3' }
    await flushPromises()
    await nextTick()
    expect(useReportsStore().expandedId).toBe('r-3')
    expect(card('r-3').attributes('data-deeplinked')).toBe('true')
    expect(card('r-1').attributes('data-deeplinked')).toBeUndefined()
  })

  it('removing ?report= drops a pinned report that the list does not hold', async () => {
    await mountPanel(ReportsPanel, { tab: 'reports', report: 'r-old' }, { agentName: 'ops-a' })
    route.query = { tab: 'reports' }
    await flushPromises()
    await nextTick()
    const store = useReportsStore()
    expect(store.reports.map((r) => r.id)).toEqual(['r-1', 'r-2', 'r-3'])
    expect(card('r-old').exists()).toBe(false)
  })

  it('moving from a pinned report to a listed one drops the pin', async () => {
    await mountPanel(ReportsPanel, { tab: 'reports', report: 'r-old' }, { agentName: 'ops-a' })
    route.query = { tab: 'reports', report: 'r-1' }
    await flushPromises()
    await nextTick()
    const store = useReportsStore()
    expect(store.reports.map((r) => r.id)).toEqual(['r-1', 'r-2', 'r-3'])
    expect(store.expandedId).toBe('r-1')
  })

  it('a malformed or unknown next link drops the old pin and shows the note', async () => {
    await mountPanel(ReportsPanel, { tab: 'reports', report: 'r-old' }, { agentName: 'ops-a' })
    route.query = { tab: 'reports', report: 'bad id' }
    await flushPromises()
    await nextTick()
    expect(useReportsStore().reports.map((r) => r.id)).toEqual(['r-1', 'r-2', 'r-3'])
    expect(note().text()).toMatch(/Report not found/)
  })

  it('clearing a pin never removes a report the list itself holds', async () => {
    await mountPanel(ReportsPanel, { tab: 'reports', report: 'r-2' }, { agentName: 'ops-a' })
    useReportsStore().pinReport(null)
    expect(useReportsStore().reports.map((r) => r.id)).toEqual(['r-1', 'r-2', 'r-3'])
  })

  it('a slow, superseded lookup does not overwrite the newer link', async () => {
    let releaseOld
    api.get.mockImplementation((url) => url === '/api/reports/r-old'
      ? new Promise((resolve) => { releaseOld = () => resolve({ data: OLD }) })
      : routeTable(url))
    await mountPanel(ReportsPanel, { tab: 'reports', report: 'r-old' }, { agentName: 'ops-a' })
    route.query = { tab: 'reports', report: 'r-3' }
    await flushPromises()
    await nextTick()
    releaseOld()
    await flushPromises()
    await nextTick()
    const store = useReportsStore()
    expect(store.expandedId).toBe('r-3')
    expect(store.reports.some((r) => r.id === 'r-old')).toBe(false)
    expect(card('r-3').attributes('data-deeplinked')).toBe('true')
  })

  it('without ?report= nothing is expanded and no note shows', async () => {
    await mountPanel(ReportsPanel, { tab: 'reports' }, { agentName: 'ops-a' })
    expect(useReportsStore().expandedId).toBe(null)
    expect(note().exists()).toBe(false)
    expect(scrolled).toEqual([])
  })
})

describe('Operations Reports tab — ?report= deep link', () => {
  it('expands, scrolls to and highlights the linked report', async () => {
    await mountPanel(ReportsPanelFleet, { tab: 'reports', report: 'r-3' })
    const store = useFleetReportsStore()
    expect(store.expandedId).toBe('r-3')
    expect(scrolled).toEqual(['r-3'])
    expect(card('r-3').attributes('data-deeplinked')).toBe('true')
    expect(note().exists()).toBe(false)
  })

  it("any agent's report the viewer can read is fetched and pinned", async () => {
    await mountPanel(ReportsPanelFleet, { tab: 'reports', report: 'r-elsewhere' })
    const store = useFleetReportsStore()
    expect(store.reports[0].id).toBe('r-elsewhere')
    expect(store.expandedId).toBe('r-elsewhere')
  })

  it('returning without ?report= does not keep the old pinned report', async () => {
    await mountPanel(ReportsPanelFleet, { tab: 'reports', report: 'r-elsewhere' })
    wrapper.unmount()
    route.query = { tab: 'reports' }
    wrapper = shallowMount(ReportsPanelFleet, { attachTo: document.body, global: { stubs: { RouterLink: RouterLinkStub } } })
    await flushPromises()
    await flushPromises()
    expect(useFleetReportsStore().reports.map((r) => r.id)).toEqual(['r-1', 'r-2', 'r-3'])
  })

  it('an unknown id shows a "report not found" note', async () => {
    await mountPanel(ReportsPanelFleet, { tab: 'reports', report: 'nope-404' })
    expect(note().text()).toMatch(/Report not found/)
    expect(useFleetReportsStore().expandedId).toBe(null)
  })

  it("each row's agent link opens that report on the agent's tab", async () => {
    await mountPanel(ReportsPanelFleet, { tab: 'reports' })
    const link = card('r-2').findComponent(RouterLinkStub)
    expect(link.exists()).toBe(true)
    expect(link.props('to')).toBe('/agents/ops-a?tab=reports&report=r-2')
  })
})
