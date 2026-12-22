// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { createAmbient } from '../../public/brain-orb/ambient-mode.js'

const HUD_IDS = [
  'ambientHud', 'amLabels', 'amVerb', 'amWhat', 'amSrc', 'amUsed', 'amUsedCap',
  'amNotes', 'amLinks', 'amFresh', 'amLed', 'amStatus',
  'amRunK', 'amRun', 'amNext', 'amQueue', 'amCtx', 'amDay', 'amCost',
  'amMood', 'amMoodWord', 'amMoodWhy', 'amMissing',
  'amTicks', 'amClock', 'amDate', 'amAgent',
]

function mountHud() {
  document.body.innerHTML = ''
  for (const id of HUD_IDS) {
    const el = document.createElement('div')
    el.id = id
    document.body.appendChild(el)
  }
}

function makeCtx(agentBase = '/api/agents/demo') {
  class Vec3 {
    constructor(x = 0, y = 0, z = 0) { this.x = x; this.y = y; this.z = z }
    clone() { return new Vec3(this.x, this.y, this.z) }
    copy(v) { this.x = v.x; this.y = v.y; this.z = v.z; return this }
  }
  return {
    THREE: { Vector3: Vec3 },
    nodes: () => [],
    data: () => ({ meta: { total_nodes: 0, total_edges: 0 }, nodes: [], edges: [] }),
    indexOf: () => null,
    heat: () => null,
    root: { add: () => {}, remove: () => {}, updateMatrixWorld: () => {}, matrixWorld: {} },
    scene: { add: () => {}, remove: () => {} },
    camera: {},
    focus: () => {},
    setOrbState: () => {},
    snapshot: () => ({}),
    restore: () => {},
    agentBase: () => agentBase,
    agentName: () => 'demo',
    headers: () => ({}),
  }
}

const jsonResponse = (body, status = 200) => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => body,
})

describe('brain orb ambient-mode feed state honesty (#5087)', () => {
  let ambient

  beforeEach(() => {
    vi.useFakeTimers()
    mountHud()
  })

  afterEach(() => {
    if (ambient && ambient.active) ambient.exit()
    ambient = null
    vi.restoreAllMocks()
    vi.useRealTimers()
  })

  it('does not claim runs are not visible or nothing is scheduled while connecting', () => {
    vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})))
    ambient = createAmbient(makeCtx())
    ambient.enter()

    expect(document.getElementById('amVerb').textContent).toBe('connecting')
    expect(document.getElementById('amRun').textContent).toBe('–')
    expect(document.getElementById('amNext').textContent).toBe('–')
  })

  it('does not claim runs are not visible or nothing is scheduled when the feed is lost', async () => {
    vi.stubGlobal('fetch', vi.fn(() => Promise.reject(new Error('network down'))))
    ambient = createAmbient(makeCtx())
    ambient.enter()

    // First poll fails (fails = 1), second poll at 15s marks feed as lost (fails = 2)
    await vi.advanceTimersByTimeAsync(15000)

    expect(ambient.debug().feed).toBe('lost')
    expect(document.getElementById('amVerb').textContent).toBe('live feed lost')
    expect(document.getElementById('amRun').textContent).toBe('–')
    expect(document.getElementById('amNext').textContent).toBe('–')
  })

  it('shows "not visible to you" only when the feed is up and runs are forbidden', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url) => {
      if (url.endsWith('/api/agents/demo')) return jsonResponse({ status: 'running' })
      if (url.includes('/executions')) return jsonResponse({ detail: 'forbidden' }, 403)
      if (url.includes('/queue')) return jsonResponse({ queue_length: 0 })
      if (url.includes('/schedules')) return jsonResponse([])
      return jsonResponse({}, 404)
    }))
    ambient = createAmbient(makeCtx())
    ambient.enter()
    await vi.advanceTimersByTimeAsync(0)

    expect(ambient.debug().feed).toBe('no-runs')
    expect(document.getElementById('amRun').textContent).toBe('not visible to you')
    expect(document.getElementById('amNext').textContent).toBe('nothing scheduled')
  })

  it('shows "–" for next when schedules fail to load', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url) => {
      if (url.endsWith('/api/agents/demo')) return jsonResponse({ status: 'running' })
      if (url.includes('/executions')) return jsonResponse([])
      if (url.includes('/queue')) return jsonResponse({ queue_length: 0 })
      if (url.includes('/schedules')) return jsonResponse({ detail: 'error' }, 500)
      return jsonResponse({}, 404)
    }))
    ambient = createAmbient(makeCtx())
    ambient.enter()
    await vi.advanceTimersByTimeAsync(0)

    expect(ambient.debug().feed).toBe('ok')
    expect(document.getElementById('amRun').textContent).toBe('none yet')
    expect(document.getElementById('amNext').textContent).toBe('–')
    expect(document.getElementById('amSrc').textContent).toBe('')
  })
})
