// @vitest-environment jsdom
/**
 * trinity-enterprise#1554 — the Measures tab, mounted: loading, failed, empty
 * and ready; the period and version pickers re-read with their query; the
 * five tiles; one bar per step in the machine or person colour; the
 * longest-wait sentence; the by-day bars with a labelled version mark; the
 * step table; too few runs says so and shows no percentile; cost "Not
 * recorded" where null and the token-counts line. No key, slug or id rendered.
 * Also: the workflow page's Measures tab mounts it (no "not built" card).
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises, RouterLinkStub } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { reactive } from 'vue'

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
vi.mock('axios', () => {
  const inst = {
    get: (...a) => http.get(...a),
    post: (...a) => http.post(...a),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    defaults: { headers: { common: {} } },
  }
  return { default: { ...inst, create: () => inst } }
})
globalThis.ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} }
const route = reactive({ params: { slug: 'release-note-x1' } })
vi.mock('vue-router', async (orig) => ({ ...(await orig()), useRoute: () => route }))

import WorkflowMeasuresTab from '../../src/views/enterprise/workflows/WorkflowMeasuresTab.vue'
import WorkflowDetail from '../../src/views/enterprise/workflows/WorkflowDetail.vue'
import { setReader } from '../../src/stores/workflows'

const NEVER = /release-note-x1|wf-id-1|st_draft|st_approve|st_publish|version_not_in_workflow|days_invalid/
const STEPS = [
  { key: 'st_draft', name: 'Draft the note', kind: 'ai', kind_label: 'AI', times_run: 44, typical_seconds: 72, typical_text: '1m 12s', retries: 2, machine_seconds: 3000, person_wait_seconds: 0, cost: 1.76, cost_text: '$1.76' },
  { key: 'st_approve', name: 'Approve', kind: 'person', kind_label: 'Person', times_run: 42, typical_seconds: 241, typical_text: '4m 01s', retries: 0, machine_seconds: 0, person_wait_seconds: 10000, cost: null, cost_text: 'Not counted: a person decides.' },
  { key: 'st_publish', name: 'Publish', kind: 'script', kind_label: 'Script', times_run: 41, typical_seconds: 2, typical_text: '2.1s', retries: 0, machine_seconds: 90, person_wait_seconds: 0, cost: null, cost_text: 'Not counted: a script step.' },
]
const DAY = (date, t, vno = null) => ({ date, runs: t ? 6 : 0, typical_seconds: t, version_no: vno, text: `${date}: x.` })
const BODY = (over = {}) => ({
  id: 'wf-id-1', slug: 'release-note-x1', name: 'Release note', days: 7, version_no: null, describes_version_no: 3,
  period_text: 'The last 7 days, every version.',
  lead_time: { runs: 41, median_seconds: 372, p90_seconds: 880, median_text: '6m 12s', p90_text: '14m 40s', median_person_wait_seconds: 241, enough: true, min_runs: 5, text: 'Half of the 41 runs…' },
  counts: { started: 44, finished: 41, stopped: 2, cancelled: 0, rejected: 1, text: 'In the last 7 days, 44 runs started: 41 finished, 2 stopped at least once, 0 cancelled and 1 rejected.' },
  right_first_time: { finished: 41, first_time: 36, share: 36 / 41, days: 7, text: '88% of the 41 runs completed in the last 7 days finished with no retry, override or stop.' },
  steps: STEPS,
  longest_wait: { key: 'st_approve', name: 'Approve', seconds: 10000, text: 'Runs waited longest on a person at Approve: 2h 46m in all.' },
  per_day: [DAY('2026-12-05', 300), DAY('2026-12-06', 200), DAY('2026-12-07', 0), DAY('2026-12-08', 590, 3), DAY('2026-12-09', 400), DAY('2026-12-10', 380), DAY('2026-12-11', 372)],
  ...over,
})
const mountTab = (wf = { version_no: 3 }) => mount(WorkflowMeasuresTab, { props: { slug: 'release-note-x1', wf } })

beforeEach(() => {
  setActivePinia(createPinia())
  http.get.mockReset()
  route.params = { slug: 'release-note-x1' }
})

describe('states', () => {
  it('loading, then failed with the server sentence', async () => {
    let fail
    setReader({ measures: () => new Promise((_, rej) => { fail = rej }) })
    const w = mountTab()
    await flushPromises()
    expect(w.find('[data-testid="measures-loading"]').exists()).toBe(true)
    fail({ response: { data: { detail: { code: 'version_not_in_workflow', message: 'That version is not a version of this workflow.' } } } })
    await flushPromises()
    expect(w.text()).toContain('That version is not a version of this workflow.')
    expect(w.text()).not.toMatch(NEVER)
  })

  it('empty when no run started in the period', async () => {
    setReader({ measures: async () => BODY({ counts: { started: 0, text: 'x' } }) })
    const w = mountTab()
    await flushPromises()
    expect(w.find('[data-testid="measures-empty"]').text()).toContain('No runs in this period')
  })

  it('ready: tiles, step bars in two colours, longest wait, day chart with version mark, table', async () => {
    setReader({ measures: async () => BODY() })
    const w = mountTab()
    await flushPromises()
    expect(w.find('[data-testid="tile-typical"]').text()).toContain('6m 12s')
    expect(w.find('[data-testid="tile-p90"]').text()).toContain('14m 40s')
    expect(w.find('[data-testid="tile-rft"]').text()).toContain('88%')
    expect(w.find('[data-testid="tile-runs"]').text()).toContain('44')
    expect(w.find('[data-testid="tile-cost"]').text()).toContain('$1.76')
    const bars = w.findAll('[data-testid="measures-step-bar"]')
    expect(bars).toHaveLength(3)
    expect(bars.map((b) => b.findAll('[data-kind]').at(-1).attributes('data-kind'))).toEqual(['machine', 'person', 'machine'])
    expect(bars[1].findAll('[data-kind]').at(-1).classes()).toContain('bg-status-urgent-500')
    expect(bars[0].findAll('[data-kind]').at(-1).classes()).toContain('bg-status-info-500')
    expect(w.find('[data-testid="measures-longest-wait"]').text()).toBe('Runs waited longest on a person at Approve: 2h 46m in all.')
    expect(w.findAll('[data-testid="measures-day"]')).toHaveLength(7)
    expect(w.findAll('[data-testid="measures-version-mark"]')).toHaveLength(1)
    expect(w.find('[data-testid="measures-day-chart"]').text()).toContain('Version 3')
    const rows = w.findAll('[data-testid="measures-row"]')
    expect(rows.map((r) => r.text())).toEqual([
      expect.stringContaining('Draft the note'), expect.stringContaining('Approve'), expect.stringContaining('Publish'),
    ])
    expect(rows[2].get('[data-testid="measures-cost"]').text()).toBe('–') // an en dash where nothing applies
    expect(rows[2].get('[data-testid="measures-cost"]').attributes('title')).toBe('Not counted: a script step.')
    expect(w.find('[data-testid="measures-tokens"]').text()).toContain('Token counts are not kept')
    expect(w.text()).not.toMatch(NEVER)
  })
})

describe('too few runs and null cost', () => {
  it('too few runs says so and shows no percentile; AI cost null says "Not recorded"', async () => {
    setReader({ measures: async () => BODY({
      lead_time: { runs: 2, median_seconds: null, p90_seconds: null, median_text: null, p90_text: null, enough: false, min_runs: 5,
        text: 'Only 2 runs completed in the last 7 days: too few to say what is typical (at least 5 are needed).' },
      steps: STEPS.map((s) => (s.kind === 'ai' ? { ...s, cost: null, cost_text: 'Not recorded' } : s)),
    }) })
    const w = mountTab()
    await flushPromises()
    expect(w.find('[data-testid="measures-too-few"]').text()).toContain('too few to say what is typical')
    expect(w.find('[data-testid="tile-p90"]').text()).not.toMatch(/\d+m|\d+s/)
    expect(w.find('[data-testid="tile-typical"]').text()).toContain('Too few runs')
    expect(w.find('[data-testid="tile-cost"]').text()).toContain('Not recorded')
    expect(w.findAll('[data-testid="measures-row"]')[0].text()).toContain('Not recorded')
  })
})

describe('pickers', () => {
  it('the period and version pickers re-read with days and version', async () => {
    const measures = vi.fn(async () => BODY())
    setReader({ measures })
    const w = mountTab()
    await flushPromises()
    expect(measures).toHaveBeenLastCalledWith('release-note-x1', 30, null)
    await w.findAll('[data-testid="measures-period"] button').find((b) => b.text() === '7 days').trigger('click')
    await flushPromises()
    expect(measures).toHaveBeenLastCalledWith('release-note-x1', 7, null)
    const opts = w.findAll('select option').map((o) => o.text())
    expect(opts).toEqual(['Every version', 'Version 3', 'Version 2', 'Version 1'])
    await w.find('select').setValue('2')
    await flushPromises()
    expect(measures).toHaveBeenLastCalledWith('release-note-x1', 7, '2')
  })
})

describe('the workflow page', () => {
  it('the Measures tab mounts the measures, not a placeholder', async () => {
    const measures = vi.fn(async () => BODY())
    setReader({ workflow: async () => ({ id: 'wf-id-1', name: 'Release note', status: 'active', status_text: 'Active', version_no: 3, steps: [{ key: 'st_draft', name: 'Draft the note', kind: 'ai', after: [] }], may: {} }), measures })
    const w = mount(WorkflowDetail, { global: { stubs: { NavBar: true, 'router-link': RouterLinkStub, RouterLink: RouterLinkStub } } })
    await flushPromises()
    await w.findAll('[role="tab"]').find((t) => t.text() === 'Measures').trigger('click')
    await flushPromises()
    expect(w.find('[data-testid="workflow-tab-not-built"]').exists()).toBe(false)
    expect(w.find('[data-testid="tile-typical"]').text()).toContain('6m 12s')
    expect(measures).toHaveBeenCalled()
  })
})
