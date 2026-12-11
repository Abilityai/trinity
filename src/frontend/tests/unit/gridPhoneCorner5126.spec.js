/**
 * #5126 — the Grid's corner at phone width.
 *
 * Below 768 px the zoom buttons sit at the canvas's top-left with the
 * percentage under them, the legend has a row of its own above the app's
 * corner button, and the top banners sit under the zoom column. From 768 px up
 * nothing moved. `firstViewObstacles` is where the fit math copies those
 * positions, so it is pinned here at both widths; the numbers the CSS draws at
 * come from the same `PHONE_CORNER` (FleetGrid hands them to its root as CSS
 * variables: fleetGridPhoneCorner5126.mount.spec.js).
 */
import { describe, it, expect } from 'vitest'
import {
  firstViewObstacles, firstLoadFit, firstLoadLayout, orgMeta,
  GRID_PHONE_QUERY, PHONE_CORNER, PHONE_GREETING_BOTTOM, legendHeight, phoneCornerVars,
} from '@/utils/gridOrg'
import { cellXY, CELL_W, CELL_H } from '@/utils/gridLayout'

const [ORG, TILES_BTN, ZOOM, READOUT, LEGEND] = [0, 1, 2, 3, 4]
const overlap = (a, b) => a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h

describe('#5126 — from 768 px up the boxes are where they were', () => {
  const wide = (w, h) => [
    { x: w - 16 - 270, y: 14, w: 270, h: 36 },
    { x: w - 16 - 60, y: 58, w: 60, h: 30 },
    { x: 14, y: h - 14 - 86, w: 30, h: 86 },
    { x: 50, y: h - 18 - 20, w: 32, h: 20 },
    { x: w - 84 - 320, y: h - 14 - 30, w: 320, h: 30 },
  ]

  it('with no third argument, and with phone off', () => {
    for (const [w, h] of [[1440, 800], [768, 790], [1377, 789], [560, 700]]) {
      expect(firstViewObstacles(w, h)).toEqual(wide(w, h))
      expect(firstViewObstacles(w, h, { phone: false })).toEqual(wide(w, h))
    }
  })

  it('a narrow canvas alone is not a phone (the assistant open beside the Grid)', () => {
    // 560 px of canvas in a 1280 px window: the zoom buttons stay bottom-left.
    expect(firstViewObstacles(560, 700)[ZOOM]).toEqual({ x: 14, y: 700 - 14 - 86, w: 30, h: 86 })
  })
})

describe('#5126 — below 768 px', () => {
  it('asks the breakpoint as "not wide", so an unanswered query means wide', () => {
    expect(GRID_PHONE_QUERY).toBe('not all and (min-width: 768px)')
  })

  it('390×610: zoom buttons top-left, percentage under them, legend on its own row above the corner', () => {
    expect(firstViewObstacles(390, 610, { phone: true })).toEqual([
      { x: 79, y: 14, w: 295, h: 36 },        // the org toolbar, where it was
      { x: 314, y: 58, w: 60, h: 30 },        // the Tiles button, where it was
      { x: 14, y: 14, w: 30, h: 86 },         // zoom buttons
      { x: 14, y: 106, w: 33, h: 20 },        // percentage
      { x: 14, y: 610 - 88 - 30, w: 341, h: 30 },   // legend, one row
    ])
  })

  it('the percentage sits under the buttons, never beside them', () => {
    const b = firstViewObstacles(390, 610, { phone: true })
    expect(b[READOUT].x).toBe(b[ZOOM].x)
    expect(b[READOUT].y).toBeGreaterThanOrEqual(b[ZOOM].y + b[ZOOM].h)
  })

  it('the legend never leaves the canvas: where it does not fit one row it takes two', () => {
    for (const w of [320, 355, 360, 368]) {
      const legend = firstViewObstacles(w, 610, { phone: true })[LEGEND]
      expect(legend.w).toBe(w - 28)
      expect(legend.h).toBe(legendHeight(2))
      expect(legend.y + legend.h).toBe(610 - PHONE_CORNER.legendBottom)
    }
    for (const w of [369, 390, 430, 767]) {
      const legend = firstViewObstacles(w, 610, { phone: true })[LEGEND]
      expect(legend.w).toBe(341)
      expect(legend.h).toBe(legendHeight(1))
    }
  })

  it('every box is inside the canvas and no two meet, down to a 360×266 canvas (390×500 and 360×500 screens)', () => {
    for (const [w, h] of [[390, 610], [390, 266], [360, 610], [360, 266], [430, 700], [767, 800]]) {
      const boxes = firstViewObstacles(w, h, { phone: true })
      for (const b of boxes) {
        expect(b.x, `${w}x${h}`).toBeGreaterThanOrEqual(0)
        expect(b.y, `${w}x${h}`).toBeGreaterThanOrEqual(0)
        expect(b.x + b.w, `${w}x${h}`).toBeLessThanOrEqual(w)
        expect(b.y + b.h, `${w}x${h}`).toBeLessThanOrEqual(h)
      }
      for (let i = 0; i < boxes.length; i++) {
        for (let j = i + 1; j < boxes.length; j++) {
          expect(overlap(boxes[i], boxes[j]), `${w}x${h}: boxes ${i} and ${j}`).toBe(false)
        }
      }
    }
  })

  it('the legend row is above the app\'s corner buttons (assistant: top edge 76 px up; help: 80 px)', () => {
    expect(PHONE_CORNER.legendBottom).toBeGreaterThanOrEqual(80 + 8)
  })

  it('the top banners sit under the zoom column and clear the percentage, not only the buttons', () => {
    const b = firstViewObstacles(390, 610, { phone: true })
    expect(PHONE_CORNER.bannerTop).toBeGreaterThanOrEqual(b[READOUT].y + b[READOUT].h + 8)
    expect(PHONE_CORNER.bannerTop).toBeGreaterThan(b[ZOOM].y + b[ZOOM].h)
    expect(PHONE_CORNER.bannerTop).toBeGreaterThan(b[ORG].y + b[ORG].h)
    expect(PHONE_CORNER.bannerTop).toBeGreaterThan(b[TILES_BTN].y + b[TILES_BTN].h)
  })

  it('the CSS draws at the numbers the fit math uses', () => {
    const b = firstViewObstacles(390, 610, { phone: true })
    expect(phoneCornerVars()).toEqual({
      '--phone-inset': `${b[ZOOM].x}px`,
      '--phone-zoom-top': `${b[ZOOM].y}px`,
      '--phone-zoomlvl-top': `${b[READOUT].y}px`,
      '--phone-banner-top': `${PHONE_CORNER.bannerTop}px`,
      '--phone-legend-bottom': `${610 - (b[LEGEND].y + b[LEGEND].h)}px`,
      '--phone-legend-row-gap': `${PHONE_CORNER.legendRowGap}px`,
    })
    expect(b[LEGEND].x).toBe(b[ZOOM].x)
  })
})

describe('#5126 — the legend\'s height and the greeting above it', () => {
  it('one row is 30 px (measured); two rows add a line and the row gap', () => {
    expect(legendHeight(1)).toBe(30)
    expect(legendHeight(2)).toBe(30 + 16 + PHONE_CORNER.legendRowGap)
  })

  it('the greeting is derived from a legend wrapped to two rows, plus a gap', () => {
    const twoRowTop = PHONE_CORNER.legendBottom + legendHeight(2)
    expect(PHONE_GREETING_BOTTOM).toBe(twoRowTop + 8)
    // and so it clears the one-row legend too
    expect(PHONE_GREETING_BOTTOM).toBeGreaterThan(PHONE_CORNER.legendBottom + legendHeight(1))
  })
})

describe('#5126 — the first view on a phone keeps the cards off the moved controls', () => {
  const SYSTEM = { name: 'trinity-system', is_system: true, tags: [] }
  const CHIEF = { name: 'corbin', tags: ['dept-headquarters'] }
  const BRAIN = { name: 'cornelius', tags: ['dept-headquarters', 'reports-to-corbin'] }
  const CORE = ['corbin', 'cornelius']
  const FOUR = ['widget:fleet-summary', 'widget:capacity', 'widget:subscriptions', 'widget:executions']
  const agents = [SYSTEM, BRAIN, CHIEF]
  const box = (f, p) => {
    const [x, y] = cellXY(p.c, p.r)
    return { l: (x - 28) * f.z + f.tx, t: y * f.z + f.ty, r: (x + CELL_W) * f.z + f.tx, b: (y + CELL_H) * f.z + f.ty }
  }

  it('390×610 and 430×700: every card inside the canvas and off every phone box', () => {
    for (const tileCols of [null, 2]) {
      const l = firstLoadLayout(agents, FOUR, orgMeta(agents), CORE, { tileCols })
      for (const [w, h] of [[390, 610], [430, 700]]) {
        const obstacles = firstViewObstacles(w, h, { phone: true })
        const f = firstLoadFit(l, w, h, { obstacles })
        for (const p of Object.values(l)) {
          const b = box(f, p)
          expect(b.l).toBeGreaterThanOrEqual(0)
          expect(b.t).toBeGreaterThanOrEqual(0)
          expect(b.r).toBeLessThanOrEqual(w)
          expect(b.b).toBeLessThanOrEqual(h)
          for (const o of obstacles) {
            expect(b.r <= o.x || b.l >= o.x + o.w || b.b <= o.y || b.t >= o.y + o.h, `${w}x${h} cols ${tileCols}`).toBe(true)
          }
        }
      }
    }
  })
})
