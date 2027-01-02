// @vitest-environment jsdom
/**
 * #5567 — "Daily activity (UTC)" in schedule analytics drew no bars.
 *
 * A bar's height is a percentage, and a percentage needs a parent that has a
 * height. The row aligned its days to the bottom (`items-end`), so a day was
 * only as tall as its content, and its content is those percentages: 0px.
 *
 * jsdom has no layout engine, so this spec mounts the card, compiles the
 * classes it rendered through the real `tailwind.config.js`, and works each
 * height out from the computed styles by the CSS rules the chart relies on
 * (`heightOf`). It asserts pixels, so any layout that gives a day its height
 * passes.
 */
import { describe, it, expect, vi, beforeAll, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import postcss from 'postcss'
import tailwindcss from 'tailwindcss'
import loadConfig from 'tailwindcss/loadConfig.js'

const api = vi.hoisted(() => ({ get: null }))
vi.mock('../../src/api', () => ({ default: { get: (...a) => api.get(...a) } }))

import ScheduleAnalyticsCard from '../../src/components/ScheduleAnalyticsCard.vue'

const CHART = 96 // h-24
const DAYS = [
  { date: '2026-03-02', success: 6, failed: 2, cost: 0.4 }, // the busiest: 8 runs
  { date: '2026-03-03', success: 4, failed: 0, cost: 0.2 },
  { date: '2026-03-04', success: 0, failed: 0, cost: 0 },
  { date: '2026-03-05', success: 0, failed: 2, cost: 0 },
]
const answer = (timeline) => ({
  total_executions: timeline.reduce((n, d) => n + d.success + d.failed, 0),
  success_rate: 0.75, duration_ms: { p50: 1000, p95: 2000, p99: 3000 }, cost: { total: 0.6 },
  tool_calls: { total_calls: 0, top: [] }, sampled: false, timeline,
})

let w
let sheet
async function show(timeline) {
  api.get = async () => ({ data: answer(timeline) })
  w = mount(ScheduleAnalyticsCard, { props: { agentName: 'scout', scheduleId: 's1' }, attachTo: document.body })
  await flushPromises()
}

const day = (date) => w.find(`[title^="${date}"]`).element
const bar = (date, kind) => day(date).querySelector(`[style*="height"].bg-status-${kind}-500`)

/** The used height in px of an in-flow box of this chart; null = only as tall as its content. */
function heightOf(el) {
  const own = getComputedStyle(el)
  const length = own.height.match(/^([\d.]+)(px|rem|%)$/)
  if (length?.[2] === 'px') return Number(length[1])
  if (length?.[2] === 'rem') return Number(length[1]) * 16
  if (el === document.body) return null
  const parent = heightOf(el.parentElement)
  if (length) return parent === null ? null : (Number(length[1]) / 100) * parent
  const box = getComputedStyle(el.parentElement)
  if (box.display !== 'flex') return null
  if (box.flexDirection.startsWith('column')) return Number(own.flexGrow) > 0 ? parent : null
  const align = ['', 'auto'].includes(own.alignSelf) ? box.alignItems : own.alignSelf
  return ['', 'normal', 'stretch'].includes(align) ? parent : null
}

beforeAll(async () => {
  await show(DAYS)
  const config = loadConfig(resolve(dirname(fileURLToPath(import.meta.url)), '../../tailwind.config.js'))
  const { css } = await postcss([
    tailwindcss({ ...config, content: [{ raw: w.html() }], corePlugins: { preflight: false } }),
  ]).process('@tailwind utilities;', { from: undefined })
  w.unmount()
  sheet = document.createElement('style')
  sheet.textContent = css
}, 60000)
beforeEach(() => document.head.append(sheet))
afterEach(() => w.unmount())

describe('#5567 — the daily activity chart draws its bars', () => {
  it('every day is as tall as the chart, so its bars have a height and the whole day can be hovered', async () => {
    await show(DAYS)
    for (const { date } of DAYS) expect(heightOf(day(date)), date).toBe(CHART)
  })

  it('a day draws its runs in proportion to the busiest day', async () => {
    await show(DAYS)
    expect(heightOf(bar('2026-03-02', 'success'))).toBeCloseTo(CHART * 6 / 8)
    expect(heightOf(bar('2026-03-02', 'danger'))).toBeCloseTo(CHART * 2 / 8)
    expect(heightOf(bar('2026-03-03', 'success'))).toBeCloseTo(CHART * 4 / 8)
    expect(heightOf(bar('2026-03-05', 'danger'))).toBeCloseTo(CHART * 2 / 8)
  })

  it('one run is still drawn beside a day with hundreds', async () => {
    await show([
      { date: '2026-03-02', success: 287, failed: 1, cost: 0 },
      { date: '2026-03-03', success: 1, failed: 0, cost: 0 },
    ])
    // a third of a pixel by proportion, which a screen does not draw
    for (const el of [bar('2026-03-02', 'danger'), bar('2026-03-03', 'success')]) {
      expect(heightOf(el)).toBeLessThan(0.5)
      expect(getComputedStyle(el).minHeight).toBe('1px')
    }
  })

  it('a day without runs draws no bar', async () => {
    await show(DAYS)
    for (const kind of ['success', 'danger']) expect(bar('2026-03-04', kind)).toBeNull()
    expect(bar('2026-03-03', 'danger')).toBeNull()
  })
})
