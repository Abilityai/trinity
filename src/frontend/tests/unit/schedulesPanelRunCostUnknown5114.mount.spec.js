// @vitest-environment jsdom
/**
 * #5114 — the run detail popup of the Schedules tab says the same as the
 * execution page: an ended run with no recorded cost is not "$0".
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { nextTick } from 'vue'

vi.mock('axios', () => {
  const instance = {
    get: vi.fn(async () => ({ data: [] })),
    post: vi.fn(async () => ({ data: {} })),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
  }
  return { default: { ...instance, create: vi.fn(() => instance) } }
})

import SchedulesPanel from '../../src/components/SchedulesPanel.vue'

async function costText(over) {
  const w = mount(SchedulesPanel, {
    props: { agentName: 'fin' },
    global: { stubs: { 'router-link': true, ModelSelector: true, SkeletonLoader: true, ScheduleAnalyticsCard: true } },
  })
  w.vm.selectedExecution = { id: 'exec-1', status: 'failed', message: 'x',
    triggered_by: 'schedule', started_at: '2026-10-08T10:00:00Z', ...over }
  for (let i = 0; i < 4; i++) { await nextTick(); await flushPromises() }
  const text = w.find('[data-testid="schedule-run-cost"]').text()
  w.unmount()
  return text
}

describe('schedule run detail cost (#5114)', () => {
  beforeEach(() => setActivePinia(createPinia()))

  it.each([
    ['a timed-out run with no recorded cost', { cost: null }, '—'],
    ['a recorded cost', { cost: 0.168669 }, '$0.17'],
    ['a recorded zero', { cost: 0 }, '$0'],
    ['a skipped run', { status: 'skipped', cost: null }, '$0'],
    ['a running run', { status: 'running', cost: null }, '$0'],
  ])('%s', async (_name, over, expected) => {
    expect(await costText(over)).toBe(expected)
  })
})
