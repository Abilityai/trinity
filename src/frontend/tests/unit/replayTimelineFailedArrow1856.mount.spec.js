// @vitest-environment jsdom
/**
 * trinity-enterprise#1856 — a failed call between two agents is red at once.
 *
 * The live event that says a call failed carries no error text any more: it
 * carries the new state. The bar already turned red from the state; the arrow
 * read only the error text, so it stayed blue until the timeline was re-read.
 *
 * Mounted: the real timeline, with the rows the store hands it.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }) }))
vi.mock('axios', () => {
  const inst = {
    get: vi.fn(() => Promise.resolve({ data: {} })),
    post: vi.fn(() => Promise.resolve({ data: {} })),
    put: vi.fn(() => Promise.resolve({ data: {} })),
    delete: vi.fn(() => Promise.resolve({ data: {} })),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    defaults: { headers: { common: {} } },
  }
  return { default: Object.assign(inst, { create: () => inst }) }
})

import ReplayTimeline from '@/components/ReplayTimeline.vue'

const AGENTS = [
  { name: 'alpha', status: 'running', runtime: 'claude-code', tags: [], is_owner: true },
  { name: 'omega', status: 'running', runtime: 'claude-code', tags: [], is_owner: true },
]
const STUBS = { AgentAvatar: true, RuntimeBadge: true, RunningStateToggle: true, AutonomyToggle: true, CapacityMeter: true, RouterLink: true }
const RED = '#ef4444'

let wrapper
beforeEach(() => setActivePinia(createPinia()))
afterEach(() => wrapper?.unmount())

// alpha calls omega; omega's own run starts at the same moment. Rows as the
// store keeps them after a live event: a state, and no error text.
async function timelineWithCall(status) {
  const end = Date.now()
  const at = new Date(end - 3600e3).toISOString()
  wrapper = mount(ReplayTimeline, {
    props: {
      agents: AGENTS, nodes: [],
      events: [
        { activity_id: 'run', activity_type: 'chat_start', source_agent: 'omega', target_agent: null,
          timestamp: at, status: 'completed', duration_ms: 60000, error: null, triggered_by: 'agent' },
        { activity_id: 'call', activity_type: 'agent_collaboration', source_agent: 'alpha', target_agent: 'omega',
          timestamp: at, status, duration_ms: null, error: null, triggered_by: 'agent' },
      ],
      timelineStart: new Date(end - 24 * 3600e3).toISOString(), timelineEnd: new Date(end).toISOString(),
    },
    global: { stubs: STUBS },
  })
  await flushPromises()
  return wrapper.findAll('line').filter((line) => line.attributes('x1') === line.attributes('x2')
    && line.attributes('y1') !== line.attributes('y2') && line.attributes('stroke-width'))
}

describe('trinity-enterprise#1856 — the arrow of a call between two agents', () => {
  it('is red as soon as the call is failed, with no error text on the row', async () => {
    const arrows = await timelineWithCall('failed')
    expect(arrows.map((a) => a.attributes('stroke'))).toContain(RED)
  })

  it('is not red for a call that completed', async () => {
    const arrows = await timelineWithCall('completed')
    expect(arrows.length).toBeGreaterThan(0)
    expect(arrows.map((a) => a.attributes('stroke'))).not.toContain(RED)
  })
})
