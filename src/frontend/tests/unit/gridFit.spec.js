import { describe, it, expect } from 'vitest'
import {
  CELL_W,
  CELL_H,
  GAP_X,
  GAP_Y,
  AVATAR_OVERHANG,
  contentBBox,
  fitTransform,
  centredStart,
  layoutBBox,
} from '@/utils/gridLayout'
import { arrangeByDept, blockOrigin, orgMeta } from '@/utils/gridOrg'

// Where the box lands on screen under a transform.
const onScreen = (b, t) => ({
  left: b.x * t.z + t.tx,
  top: b.y * t.z + t.ty,
  right: (b.x + b.w) * t.z + t.tx,
  bottom: (b.y + b.h) * t.z + t.ty,
})

describe('centredStart', () => {
  it('centres odd runs exactly and sends even-span ties left', () => {
    expect(centredStart(1, 3)).toBe(0)
    expect(centredStart(1, 4)).toBe(-1) // -1..2, centre 0.5: the tie went left
    expect(centredStart(1.5, 2)).toBe(1)
    expect(centredStart(0.5, 1)).toBe(0)
    expect(Object.is(centredStart(0, 1), 0)).toBe(true) // never -0
  })
})

describe('contentBBox', () => {
  it('adds the avatar overhang on the left of the tile box', () => {
    const layout = { a: { c: 0, r: 0 }, b: { c: 2, r: 1 } }
    const t = layoutBBox(layout)
    const b = contentBBox(layout)
    expect(b.x).toBe(t.x - AVATAR_OVERHANG)
    expect(b.w).toBe(t.w + AVATAR_OVERHANG)
    expect(b.y).toBe(t.y)
    expect(b.h).toBe(t.h)
  })

  it('grows to hold a department frame whose header rises above the top row', () => {
    const layout = { a: { c: 0, r: 0 } }
    const zone = { x: -22, y: -34, w: CELL_W + 32, h: CELL_H + 44 }
    const b = contentBBox(layout, [zone])
    expect(b.y).toBe(-34)
    expect(b.y + b.h).toBe(CELL_H + 10)
  })

  it('ignores empty or degenerate rects', () => {
    const layout = { a: { c: 0, r: 0 } }
    expect(contentBBox(layout, [null, { x: -999, y: -999, w: 0, h: 10 }])).toEqual(contentBBox(layout))
  })
})

describe('fitTransform', () => {
  it('centres the content on both axes', () => {
    // Four info tiles in a row over a three-wide block of agents.
    const layout = {
      t0: { c: 0, r: -3 }, t1: { c: 1, r: -3 }, t2: { c: 2, r: -3 }, t3: { c: 3, r: -3 },
      a: { c: 0, r: -2 }, b: { c: 0, r: -1 }, s: { c: 2, r: -2 },
    }
    const box = contentBBox(layout)
    const t = fitTransform(box, 1440, 900)
    const s = onScreen(box, t)
    expect(s.left).toBeCloseTo(1440 - s.right, 6)
    expect(s.top).toBeCloseTo(900 - s.bottom, 6)
  })

  it('caps the zoom so a tiny fleet is not blown up, and still centres it', () => {
    const box = contentBBox({ a: { c: 5, r: 7 } })
    const t = fitTransform(box, 2000, 1400)
    expect(t.z).toBe(1.1)
    const s = onScreen(box, t)
    expect((s.left + s.right) / 2).toBeCloseTo(1000, 6)
    expect((s.top + s.bottom) / 2).toBeCloseTo(700, 6)
  })

  it('fits a large fleet inside the padding', () => {
    const layout = {}
    for (let i = 0; i < 40; i++) layout[`a${i}`] = { c: i % 8, r: Math.floor(i / 8) }
    const box = contentBBox(layout)
    const t = fitTransform(box, 1200, 800, { pad: 56 })
    const s = onScreen(box, t)
    expect(s.left).toBeGreaterThanOrEqual(27.99)
    expect(s.top).toBeGreaterThanOrEqual(27.99)
    expect(s.right).toBeLessThanOrEqual(1200 - 27.99)
    expect(s.bottom).toBeLessThanOrEqual(800 - 27.99)
  })

  it('returns null for an unmeasured viewport (the caller fits again once sized)', () => {
    const box = contentBBox({ a: { c: 0, r: 0 } })
    expect(fitTransform(box, 0, 900)).toBeNull()
    expect(fitTransform(box, 1440, 0)).toBeNull()
  })
})

describe('blockOrigin', () => {
  it('leaves a block at the origin when there are no info tiles', () => {
    expect(blockOrigin([['a', 0, 0], ['b', 1, 0]], {})).toEqual({ c: 0, r: 0 })
  })

  it('puts the block directly under the tiles, centred on them', () => {
    const tiles = { 'widget:a': { c: 0, r: -3 }, 'widget:b': { c: 3, r: -3 } }
    expect(blockOrigin([['a', 0, 0], ['b', 1, 0]], tiles)).toEqual({ c: 1, r: -2 })
  })

  it('steps around a tile that sits where the block would go', () => {
    const tiles = { 'widget:a': { c: 0, r: 0 }, 'widget:b': { c: 0, r: 1 } }
    const o = blockOrigin([['a', 0, 0]], tiles)
    expect(o.r).toBe(2)
    expect(o.c).toBe(0)
  })
})

describe('arrangeByDept under info tiles', () => {
  const AGENTS = [
    { name: 'alpha', tags: ['dept-eng'] },
    { name: 'beta', tags: ['dept-eng'] },
    { name: 'gamma', tags: ['dept-ops'] },
  ]
  it('moves the department blocks as one block centred under the tiles', () => {
    const tiles = {
      'widget:a': { c: 0, r: -3 }, 'widget:b': { c: 1, r: -3 },
      'widget:c': { c: 2, r: -3 }, 'widget:d': { c: 3, r: -3 },
    }
    const free = arrangeByDept(AGENTS, orgMeta(AGENTS))
    const l = arrangeByDept(AGENTS, orgMeta(AGENTS), tiles)
    for (const [k, p] of Object.entries(tiles)) expect(l[k]).toEqual(p)
    // eng (2 wide) + ops (1 wide) = 3 wide, centred under columns 0..3.
    const dc = l.alpha.c - free.alpha.c
    const dr = l.alpha.r - free.alpha.r
    expect(dr).toBe(-2)
    for (const n of ['beta', 'gamma']) {
      expect(l[n].c - free[n].c).toBe(dc)
      expect(l[n].r - free[n].r).toBe(dr)
    }
    const cols = ['alpha', 'beta', 'gamma'].map((n) => l[n].c)
    expect(Math.min(...cols)).toBe(0)
    expect(Math.max(...cols)).toBe(2)
  })
})

// Guard the arithmetic the fit relies on.
it('lattice pitch constants are what the fit math assumes', () => {
  expect(CELL_W + GAP_X).toBe(424)
  expect(CELL_H + GAP_Y).toBe(266)
})
