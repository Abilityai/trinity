import { describe, it, expect } from 'vitest'
import { fitFov, sphereDiameter, sizeStep, VIEW } from '../../public/brain-orb/orb-view.js'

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
function breathe(seconds, fps, target = () => 1) {
  const dt = Math.min(0.05, 1 / fps)
  let base = 1, mt = 0, lo = Infinity, hi = -Infinity
  for (let t = 0; t < seconds; t += dt) {
    mt += dt * 0.64
    const b = 1 + (Math.sin(mt * 0.42) * 0.6 + Math.sin(mt * 0.19 + 1.3) * 0.4) * 0.009
    const s = sizeStep(base, target(t), b, dt)
    base = s.base
    if (t > 10) { lo = Math.min(lo, s.scale); hi = Math.max(hi, s.scale) }
  }
  return { lo, hi, base }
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
