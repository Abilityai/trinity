// @vitest-environment jsdom
/**
 * #5127 — a success rate is over finished runs, and a window with no finished
 * run has no rate. The backend sends `null` for it; the tile shows "—", never
 * a red 0% while every run is still going.
 *
 * The helper (`utils/successRate.js`) executed, and AgentTile MOUNTED on the
 * stats the agents list store holds.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }) }))

import AgentTile from '../../src/components/AgentTile.vue'
import { useFleetGridStore } from '../../src/stores/fleetGrid'
import { useNetworkStore } from '../../src/stores/network'
import { finishedSuccessPercent, rateLabel, ratePercent } from '../../src/utils/successRate'

const NAME = 'agent-5127'

function mountTile(stats) {
  useFleetGridStore().hydrate = vi.fn()
  useNetworkStore().executionStats = { [NAME]: stats }
  return mount(AgentTile, {
    props: { agent: { name: NAME, status: 'running', created: '2026-12-01T09:00:00Z' }, now: Date.parse('2026-12-14T12:00:00Z') },
    global: { stubs: {
      AgentAvatar: true, RuntimeBadge: true, RunningStateToggle: true, AutonomyToggle: true, 'router-link': true,
      ScanlineReveal: { template: '<div><slot /></div>' },
    } },
  })
}

beforeEach(() => setActivePinia(createPinia()))

describe('the rate helper', () => {
  it('rounds a rate and keeps "no rate" apart from 0%', () => {
    expect(ratePercent(100)).toBe(100)
    expect(ratePercent(66.7)).toBe(67)
    expect(ratePercent(0)).toBe(0)
    expect(ratePercent(null)).toBeNull()
    expect(ratePercent(undefined)).toBeNull()
    expect(ratePercent('n/a')).toBeNull()
    expect(rateLabel(0)).toBe('0%')
    expect(rateLabel(null)).toBe('—')
  })

  it('rates a list of runs over the finished ones only', () => {
    const runs = (counts) => Object.entries(counts).flatMap(([status, n]) => Array(n).fill({ status }))
    // The issue's case: 4 successful, 0 failed, 4 running, 2 skipped.
    expect(finishedSuccessPercent(runs({ success: 4, running: 4, skipped: 2 }))).toBe(100)
    expect(finishedSuccessPercent(runs({ success: 1, failed: 1, cancelled: 6, queued: 2 }))).toBe(50)
    expect(finishedSuccessPercent(runs({ success: 2, failed: 1, error: 1 }))).toBe(50)
    expect(finishedSuccessPercent(runs({ running: 3 }))).toBeNull()
    expect(finishedSuccessPercent([])).toBeNull()
    expect(finishedSuccessPercent(undefined)).toBeNull()
  })
})

describe('AgentTile success meter', () => {
  it('shows 100% for 4 successful and 6 unfinished runs', () => {
    const wrapper = mountTile({ taskCount: 10, successRate: 100, totalCost: 0 })
    const meter = wrapper.get('.sucmini')
    expect(meter.text()).toBe('Success100%')
    expect(meter.find('.sbar i').attributes('style')).toContain('width: 100%')
    expect(meter.find('b').classes()).toContain('ok')
  })

  it('shows a dash, no bar and no colour while no run has finished', () => {
    const wrapper = mountTile({ taskCount: 3, successRate: null, totalCost: 0 })
    const meter = wrapper.get('.sucmini')
    expect(meter.text()).toBe('Success—')
    expect(meter.find('.sbar').exists()).toBe(false)
    expect(meter.find('b').classes()).toEqual(['na'])
    // The run count beside it is still shown.
    expect(wrapper.get('.t-stats').text()).toContain('3 tasks')
  })

  it('still shows a real 0% in red when every finished run failed', () => {
    const wrapper = mountTile({ taskCount: 2, successRate: 0, totalCost: 0 })
    const meter = wrapper.get('.sucmini')
    expect(meter.text()).toBe('Success0%')
    expect(meter.find('b').classes()).toContain('bad')
  })
})
