// @vitest-environment jsdom
/**
 * #4893: while monitoring is off a health reading keeps its status, and the
 * API gives its age in `reading_note` — information, not an issue. The Health
 * tab must not show a healthy agent with a red "1 issue" because of it, and
 * must still show the note.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

vi.mock('axios', () => {
  const interceptors = { request: { use: vi.fn() }, response: { use: vi.fn() } }
  const instance = { get: vi.fn(), post: vi.fn(), put: vi.fn(), interceptors, defaults: { headers: { common: {} } } }
  return { default: { ...instance, create: vi.fn(() => instance) } }
})
vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }) }))

import axios from 'axios'
import MonitoringPanel from '../../src/components/MonitoringPanel.vue'
import { useAuthStore } from '../../src/stores/auth'

const NOTE = 'Last checked 3d ago (reported healthy). Monitoring is off, so this reading is not refreshed.'
const agent = (name, status, extra = {}) => ({
  name, status, docker_status: 'running', network_reachable: true, issues: [],
  last_check_at: '2026-12-02T12:00:00Z', ...extra,
})

function stubApi(agents) {
  axios.get.mockImplementation(async (url) => {
    if (url === '/api/monitoring/status') {
      return { data: {
        enabled: false, monitoring_notice: 'Monitoring is off.', last_check_at: '2026-12-02T12:00:00Z',
        summary: { total_agents: agents.length, healthy: 1, degraded: 0, unhealthy: 0, critical: 0, unknown: 0 },
        agents,
      } }
    }
    if (url === '/api/monitoring/alerts') return { data: { count: 0, alerts: [] } }
    throw new Error(`unexpected GET ${url}`)
  })
}

let wrapper
async function mountPanel() {
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().user = { role: 'admin' }
  wrapper = mount(MonitoringPanel, { global: { plugins: [pinia] } })
  await flushPromises()
  return wrapper
}

beforeEach(() => { vi.clearAllMocks() })
afterEach(() => { wrapper?.unmount(); wrapper = null })

describe('#4893 a reading kept while monitoring is off', () => {
  it('shows its age as a note, not as an issue', async () => {
    stubApi([agent('alpha', 'healthy', { reading_note: NOTE })])
    const w = await mountPanel()

    expect(w.text()).not.toMatch(/\d+ issues?/)
    expect(w.find('[data-testid="reading-note"]').text()).toBe(NOTE)
  })

  it('counts only the real issues of an agent that has some', async () => {
    stubApi([agent('bravo', 'unhealthy', { issues: ['unreachable'], reading_note: NOTE })])
    const w = await mountPanel()

    expect(w.text()).toMatch(/1 issue(?!s)/)
    expect(w.text()).toContain('unreachable')
  })

  it('still gives the age of a kept reading that has issues', async () => {
    // A days-old `unhealthy` reading must not show its issue as if it were current.
    const note = 'Last checked 3d ago (reported unhealthy). Monitoring is off, so this reading is not refreshed.'
    stubApi([agent('charlie', 'unhealthy', { issues: ['unreachable'], reading_note: note })])
    const w = await mountPanel()

    expect(w.text()).toMatch(/1 issue(?!s)/)
    expect(w.text()).toContain('unreachable')
    expect(w.find('[data-testid="reading-note"]').exists()).toBe(true)
    expect(w.find('[data-testid="reading-note"]').text()).toBe(note)
  })
})
