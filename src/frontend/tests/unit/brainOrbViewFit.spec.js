import { describe, it, expect } from 'vitest'
import { fitFov, sphereDiameter, sizeStep, fitDistance, createView, showAgentName, VIEW } from '../../public/brain-orb/orb-view.js'

// Abilityai/trinity#5071 — on a phone the Brain Orb's sphere was 171–181 % of the
// screen width, cut off on both sides. The camera's field of view is vertical, so
// the sphere was always 0.838 × the canvas height whatever the width.
// `fitFov` is the pure maths the orb's camera runs on load and on every resize.
// The sizes below are the canvases measured on the real pages: the agent page's
// frame (below its 49 px header, beside the reserved scrollbar gutter) and the
// standalone /brain-orb/ page, which fills the window.

const D = (w, h) => sphereDiameter(fitFov(w, h), h)

describe('wide screens keep the sphere exactly as it was', () => {
  it.each([
    ['agent page at 1440 × 900', 1432, 851, 713],
    ['standalone at 1440 × 900', 1440, 900, 754],
  ])('%s: the base field of view, the same diameter', (_, w, h, was) => {
    expect(fitFov(w, h)).toBe(VIEW.baseFov)
    expect(D(w, h)).toBeCloseTo(was, 0)
  })

  it('a landscape phone (844 × 390) already fits, so it is left alone', () => {
    expect(fitFov(844, 390)).toBe(VIEW.baseFov)
    expect(D(844, 390)).toBeLessThan(844 * (1 - 2 * VIEW.margin))
  })
})

describe('a narrow screen fits the whole sphere across its width, with a margin', () => {
  it.each([
    ['agent page frame, dark scrollbar (382 × 795)', 382, 795],
    ['agent page frame, light scrollbar (375 × 795)', 375, 795],
    ['standalone at 390 × 844', 390, 844],
    ['small phone 320 × 568', 320, 568],
    ['tablet portrait 768 × 1024', 768, 1024],
  ])('%s', (_, w, h) => {
    const d = D(w, h)
    // was 1.71–1.81 × the width before the fix
    expect(d).toBeLessThan(w)
    const side = (w - d) / 2
    expect(side).toBeGreaterThanOrEqual(w * VIEW.margin - 0.5)
    // and it is not shrunk further than the margin asks
    expect(side).toBeLessThanOrEqual(w * VIEW.margin + 0.5)
  })

  it('the 390 px numbers from the issue: was 666 px in a 382 px frame, now inside it', () => {
    expect(sphereDiameter(VIEW.baseFov, 795)).toBeCloseTo(666, 0)   // the reported size, base maths
    expect(D(382, 795)).toBeLessThan(382 * 0.85)
  })
})

describe('the switch between the two is continuous', () => {
  it('no jump in size where the base view stops fitting', () => {
    const h = 800
    // the width at which the base sphere is exactly the allowed size
    const edge = sphereDiameter(VIEW.baseFov, h) / (1 - 2 * VIEW.margin)
    expect(fitFov(Math.ceil(edge), h)).toBe(VIEW.baseFov)
    expect(Math.abs(D(Math.floor(edge), h) - sphereDiameter(VIEW.baseFov, h))).toBeLessThan(2)
  })

  it('narrower always means a wider field of view, never a narrower one', () => {
    let prev = 0
    for (let w = 900; w >= 200; w -= 10) {
      const f = fitFov(w, 800)
      expect(f).toBeGreaterThanOrEqual(prev)
      prev = f
    }
  })
})

describe('bad sizes fall back to the base view', () => {
  it.each([[0, 800], [400, 0], [NaN, 800], [400, -1]])('%s × %s', (w, h) => {
    expect(fitFov(w, h)).toBe(VIEW.baseFov)
  })
})

// The orb's own breath, frame by frame (orb.js animate(): two slow waves, amplitude 0.009,
// the motion clock running at 0.64 × real time, dt clamped to 0.05 s).
const breathAt = (mt) => 1 + (Math.sin(mt * 0.42) * 0.6 + Math.sin(mt * 0.19 + 1.3) * 0.4) * 0.009
function breathe(seconds, fps, target = () => 1) {
  const dt = Math.min(0.05, 1 / fps)
  let base = 1, mt = 0, lo = Infinity, hi = -Infinity, off = 0, sum = 0, n = 0
  for (let t = 0; t < seconds; t += dt) {
    mt += dt * 0.64
    const b = breathAt(mt)
    const s = sizeStep(base, target(t), b, dt)
    base = s.base
    if (t > 10) { lo = Math.min(lo, s.scale); hi = Math.max(hi, s.scale); off = Math.max(off, Math.abs(s.scale - b)); sum += s.scale; n++ }
  }
  return { lo, hi, base, off, mean: sum / n }
}

describe('breathing stays gentle at any frame rate, so the sphere keeps its margin', () => {
  it.each([[60], [30], [12]])('at %s fps the sphere breathes within ±0.9 %%', (fps) => {
    const { lo, hi } = breathe(120, fps)
    expect(hi).toBeLessThanOrEqual(1.0091)
    expect(lo).toBeGreaterThanOrEqual(0.9909)
  })

  it('at its largest breath the 390 px sphere is still inside the frame with a margin each side', () => {
    const { hi } = breathe(120, 60)
    const w = 382, d = D(w, 795) * hi
    expect((w - d) / 2).toBeGreaterThan(w * VIEW.margin * 0.9)
  })

  it('a state that contracts the orb (hungry, 0.9) still eases there', () => {
    const { base } = breathe(30, 60, (t) => (t > 5 ? 0.9 : 1))
    expect(base).toBeCloseTo(0.9, 3)
  })
})

describe('the sphere still breathes, and never drifts', () => {
  it('at rest its size follows the breath exactly', () => {
    const { off } = breathe(120, 60)
    expect(off).toBeLessThan(1e-9)
  })

  it('the breath is visible: the size swings by more than 1 % over two minutes', () => {
    const { lo, hi } = breathe(120, 60)
    expect(hi - lo).toBeGreaterThan(0.01)
  })

  it('after ten minutes at 60 fps the size still averages 1', () => {
    const { mean, base } = breathe(600, 60)
    expect(base).toBeCloseTo(1, 9)
    expect(Math.abs(mean - 1)).toBeLessThan(0.002)
  })

  it('one long frame eases all the way to the state size and no further', () => {
    expect(sizeStep(1, 0.9, 1, 5).base).toBe(0.9)
  })
})

describe('the sphere maths survives a camera inside the sphere', () => {
  it('a distance nearer than the radius still gives a finite size', () => {
    expect(Number.isFinite(sphereDiameter(52, 800, { distance: 100 }))).toBe(true)
  })
})

// a stand-in for three.js's PerspectiveCamera and the orb's root group
function fakes() {
  const camera = { aspect: 0, fov: 0, updates: 0, updateProjectionMatrix() { this.updates++ } }
  const root = { scale: { v: null, setScalar(x) { this.v = x } } }
  return { camera, root }
}

describe('createView: the camera wiring orb.js runs on load and on resize', () => {
  it('on load it fits the camera to the canvas', () => {
    const { camera, root } = fakes()
    createView({ camera, root, width: 382, height: 795 })
    expect(camera.fov).toBe(fitFov(382, 795))
    expect(camera.fov).toBeGreaterThan(VIEW.baseFov)
    expect(camera.aspect).toBeCloseTo(382 / 795, 9)
    expect(camera.updates).toBe(1)
  })

  it('a resize from wide to phone and back refits it, and wide is 52° again', () => {
    const { camera, root } = fakes()
    const view = createView({ camera, root, width: 1440, height: 900 })
    expect(camera.fov).toBe(VIEW.baseFov)
    view.resize(390, 844)
    expect(sphereDiameter(camera.fov, 844)).toBeLessThan(390 * (1 - 2 * VIEW.margin) + 0.01)
    expect(camera.aspect).toBeCloseTo(390 / 844, 9)
    view.resize(1440, 900)
    expect(camera.fov).toBe(VIEW.baseFov)
    expect(camera.updates).toBe(3)
  })
})

describe("createView.frame: the sphere's size and, in ambient mode, the camera distance", () => {
  it("sets the root's scale to the eased size times the breath", () => {
    const { camera, root } = fakes()
    const view = createView({ camera, root, width: 1440, height: 900 })
    view.frame(1 / 60, { target: 1, breathe: 1.008, distance: 330 })
    expect(root.scale.v).toBeCloseTo(1.008, 12)
  })

  it('a state that contracts the orb (hungry, 0.9) eases the root there, frame by frame', () => {
    const { camera, root } = fakes()
    const view = createView({ camera, root, width: 1440, height: 900 })
    view.frame(1 / 60, { target: 0.9, distance: 330 })
    const first = root.scale.v
    expect(first).toBeLessThan(1)
    expect(first).toBeGreaterThan(0.9)
    for (let i = 0; i < 600; i++) view.frame(1 / 60, { target: 0.9, distance: 330 })
    expect(root.scale.v).toBeCloseTo(0.9, 6)
  })

  it('outside ambient mode the distance is left alone, zoomed or not', () => {
    const { camera, root } = fakes()
    const view = createView({ camera, root, width: 382, height: 795 })
    expect(view.frame(1 / 60, { distance: 112 })).toBe(112)
    expect(view.frame(1 / 60, { distance: 250, ambient: false })).toBe(250)
  })

  it.each([
    ['agent page frame, dark (382 × 795)', 382, 795],
    ['agent page frame, light (375 × 795)', 375, 795],
    ['standalone 390 × 844', 390, 844],
    ['short phone 390 × 600', 390, 600],
    ['agent frame at 390 × 600 (382 × 551)', 382, 551],
  ])('%s: ambient focus (250) and a kept deep zoom (112) still show the whole sphere with the margin', (_, w, h) => {
    const { camera, root } = fakes()
    const view = createView({ camera, root, width: w, height: h })
    for (const asked of [250, 112, 205]) {
      const d = view.frame(1 / 60, { distance: asked, ambient: true })
      expect(sphereDiameter(camera.fov, h, { distance: d })).toBeLessThanOrEqual(w * (1 - 2 * VIEW.margin) + 0.01)
    }
    // the resting distance is never pulled nearer
    expect(view.frame(1 / 60, { distance: 330, ambient: true })).toBeGreaterThanOrEqual(330 - 0.5)
  })

  it.each([['agent page', 1432, 851], ['standalone', 1440, 900]])('wide %s: the ambient focus (250) and the resting distance are unchanged', (_, w, h) => {
    const { camera, root } = fakes()
    const view = createView({ camera, root, width: w, height: h })
    expect(view.frame(1 / 60, { distance: 250, ambient: true })).toBe(250)
    expect(view.frame(1 / 60, { distance: 330, ambient: true })).toBe(330)
  })

  it('wide: a deep manual zoom (112) kept into ambient mode is pulled back until the sphere fits', () => {
    const { camera, root } = fakes()
    const view = createView({ camera, root, width: 1440, height: 900 })
    const d = view.frame(1 / 60, { distance: 112, ambient: true })
    expect(d).toBeCloseTo(fitDistance(1440, 900, VIEW.baseFov), 9)
    expect(sphereDiameter(VIEW.baseFov, 900, { distance: d })).toBeCloseTo(1440 * (1 - 2 * VIEW.margin), 6)
  })

  it('fitDistance falls back to 0 for a canvas with no size', () => {
    expect(fitDistance(0, 800, 52)).toBe(0)
    expect(fitDistance(400, 0, 52)).toBe(0)
  })
})

describe("showAgentName: the orb's title names the agent it shows", () => {
  it('writes the name into the on-page title (not the frame\'s document title, which no tab shows)', () => {
    const el = { textContent: 'BRAIN ORB' }
    const doc = { title: 'Brain Orb — The Self-Rendering Mind', getElementById: (id) => (id === 'orbName' ? el : null) }
    showAgentName(doc, 'research-bot')
    expect(el.textContent).toBe('RESEARCH-BOT')
    expect(doc.title).toBe('Brain Orb — The Self-Rendering Mind')
  })

  it('a page without the title element is left as it is', () => {
    const doc = { title: 'x', getElementById: () => null }
    expect(() => showAgentName(doc, 'research-bot')).not.toThrow()
  })

  it('standalone (no agent): leaves the neutral title', () => {
    const el = { textContent: 'BRAIN ORB' }
    const doc = { title: 'Brain Orb — The Self-Rendering Mind', getElementById: () => el }
    showAgentName(doc, '')
    expect(el.textContent).toBe('BRAIN ORB')
    expect(doc.title).toBe('Brain Orb — The Self-Rendering Mind')
  })
})
