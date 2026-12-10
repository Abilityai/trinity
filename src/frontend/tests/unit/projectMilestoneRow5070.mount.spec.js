// @vitest-environment jsdom
/**
 * #5070 — a milestone row with a target reading must keep its name and stay
 * inside the card at any width.
 *
 * The reading used to be a `flex-none` column of three lines beside the name:
 * the value, the metric (`max-w-[12rem]`, left-aligned in a right-aligned
 * column) and the stale note (no cap at all). The note set the column's width,
 * so at 390 px the name column gave up all of its space, the column ran past
 * the card under Edit, and the row was a line taller than the others. The
 * state badge was as wide as its label, so the names started at three x's.
 *
 * jsdom has no layout engine; the measured numbers are in the PR. What this
 * pins is what decides them, read off the mounted rows:
 *   - the reading is two lines (number; state · metric), the stale sentence
 *     moves to the hover text instead of a third line;
 *   - the reading sits inside the name's own column, so it can only take
 *     width the name can spare, and its width cap is on the column, not on
 *     one line, so the lines share one right edge;
 *   - every row reserves the same height, with or without a reading;
 *   - the badge sits in a column of one width, so every name starts at one x;
 *   - a name or a reading cut short keeps its full text on hover.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'

vi.mock('@/stores/auth', () => ({
  useAuthStore: () => ({ isAuthenticated: true, authHeader: {}, logout: vi.fn() }),
}))
vi.mock('axios', () => {
  const mk = () => ({
    get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn(),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    defaults: { headers: { common: {} } },
  })
  return {
    default: Object.assign(
      { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn(), create: mk },
      { interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
        defaults: { headers: { common: {} } } },
    ),
  }
})

import ProjectMilestones from '@/components/portal/projects/ProjectMilestones.vue'

const STALE_SENTENCE = 'Stale — no new reading in over twice its cadence'
const LONG_NAME = 'Every regional team has moved its weekly reporting onto the shared assistant and retired the old spreadsheet'

const target = (over = {}) => ({
  agent_name: 'scout', metric: 'csat', label: 'Satisfaction', unit: '', target: 4.5, direction: 'up_good',
  actual: 4.1, actual_at: '2026-11-20T10:00:00Z', stale: false, freshness: 'fresh',
  agent_inactive: false, met: false,
  ...over,
})
const milestone = (id, name, over = {}) => ({
  id, name, reached_means: '', state: 'in_progress', targets: [], worst: null,
  suggest_reached: false, tasks: { total: 0, done: 0, attention: 0 }, ...over,
})
const staleT = target({ stale: true, freshness: 'stale' })
const MILESTONES = [
  milestone('ms_a', 'Scope agreed', { state: 'reached', reached_means: 'The three team leads signed the scope note.' }),
  milestone('ms_b', 'Pilot live', { reached_means: "The assistant answers in the pilot team's channel." }),
  milestone('ms_c', 'Rollout done', { state: 'not_started', reached_means: 'All three teams use it daily.' }),
  milestone('ms_d', 'Quality bar met', {
    reached_means: 'Resolution rate and satisfaction at target.',
    worst: staleT, targets: [staleT, target({ metric: 'res', label: 'Resolution rate', target: 80 })],
  }),
  // one current target, no "reached means" line
  milestone('ms_e', 'Ten partners', { worst: target({ label: 'Design partners', actual: 4, target: 10 }), targets: [target()] }),
  // no reading, no "reached means", a long name
  milestone('ms_f', LONG_NAME, { state: 'not_started' }),
]
const IDS = MILESTONES.map((m) => m.id)

let w
const q = (id) => w.element.querySelector(`[data-testid="${id}"]`)
const openBtn = (id) => q(`project-milestone-open-${id}`)
const nameEl = (id) => {
  const name = MILESTONES.find((m) => m.id === id).name
  return [...openBtn(id).querySelectorAll('span')].find((s) => s.childElementCount === 0 && s.textContent.trim() === name)
}
// the block that holds the name (and its "reached means" line): the first
// child of the open button that is not the state badge's column
const textBlock = (id) => {
  const btn = openBtn(id)
  let el = nameEl(id)
  while (el.parentElement !== btn) el = el.parentElement
  return el
}
const classes = (el) => (el.getAttribute('class') || '').split(/\s+/).filter(Boolean)
// a fixed cap of its own (`max-w-full` only keeps a line inside its column)
const hasWidthCap = (el) => classes(el).some((c) => /(^|:)max-w-(?!full$)/.test(c))

beforeEach(() => {
  document.body.innerHTML = ''
  setActivePinia(createPinia())
  w = mount(ProjectMilestones, {
    props: { project: { id: 'prj_1', milestones: MILESTONES, can: { edit: true }, rollup: {} }, myEmail: 'eva@example.com' },
    attachTo: document.body,
  })
})

describe('#5070 — the reading is two lines, the stale sentence is on hover', () => {
  it('the stale row shows the number and "Stale · Satisfaction · +1 more", not a third line', () => {
    const num = q('project-milestone-number-ms_d')
    expect(num.dataset.reading).toBe('stale')
    const text = num.textContent.replace(/\s+/g, ' ')
    expect(text).toMatch(/4\.1 ≥ 4\.5/)
    expect(q('project-milestone-reading-ms_d').textContent.trim()).toBe('Stale')
    expect(text).toMatch(/Stale · Satisfaction · \+1 more/)
    // the long sentence is not drawn: it would set the column's width again
    expect(text).not.toContain('over twice its cadence')
    // but it is still there for a person who hovers the line
    const titles = [...num.querySelectorAll('[title]')].map((e) => e.getAttribute('title'))
    expect(titles.some((t) => t.includes(STALE_SENTENCE) && t.includes('Satisfaction') && t.includes('+1 more'))).toBe(true)
  })

  it('the stale number is still greyed (never drawn as current)', () => {
    const value = q('project-milestone-number-ms_d').querySelector('span')
    expect(value.textContent).toMatch(/^4\.1/)
    expect(value.className).toContain('text-gray-500')
    expect(value.className).toContain('dark:text-gray-400')
  })

  it('a current reading with one target shows its metric and no state word or "more"', () => {
    const num = q('project-milestone-number-ms_e')
    expect(num.dataset.reading).toBe('current')
    expect(num.textContent).toContain('Design partners')
    expect(num.textContent).not.toMatch(/more|Stale/)
    expect(q('project-milestone-reading-ms_e')).toBeNull()
  })

  it('a row without a target has no reading at all', () => {
    for (const id of ['ms_a', 'ms_b', 'ms_c', 'ms_f']) expect(q(`project-milestone-number-${id}`)).toBeNull()
  })
})

describe('#5070 — the reading cannot take the name\'s width or leave the row', () => {
  it('the reading sits in the name\'s own column, which can shrink to the row', () => {
    for (const id of ['ms_d', 'ms_e']) {
      const block = textBlock(id)
      expect(block.contains(q(`project-milestone-number-${id}`))).toBe(true)
      expect(classes(block)).toContain('min-w-0')
      expect(classes(block)).toContain('flex-1')
      // the reading itself may shrink: it is never a fixed-size flex column
      expect(classes(q(`project-milestone-number-${id}`))).not.toContain('flex-none')
    }
  })

  it('the width cap is on the reading, not on one of its lines, and every line truncates', () => {
    const num = q('project-milestone-number-ms_d')
    expect(hasWidthCap(num)).toBe(true)
    const lines = [...num.children].filter((c) => c.textContent.trim() && c.getAttribute('aria-hidden') !== 'true')
    expect(lines).toHaveLength(2)
    for (const line of lines) {
      expect(hasWidthCap(line)).toBe(false)
      expect(classes(line)).toContain('truncate')
    }
  })

  it('the Edit button stays outside the row\'s opening button (it never shares its width)', () => {
    for (const id of IDS) expect(openBtn(id).contains(q(`project-milestone-edit-${id}`))).toBe(false)
  })
})

describe('#5070 — rows of one height, names on one vertical line', () => {
  it('every row reserves the same height, with or without a reading or a second line', () => {
    const blocks = IDS.map((id) => textBlock(id).getAttribute('class'))
    expect(new Set(blocks).size).toBe(1)
    // a floor for the stacked (narrow) layout and one for the side-by-side one
    expect(classes(textBlock('ms_a')).filter((c) => /(^|:)min-h-/.test(c)).length).toBe(2)
  })

  it('every state badge sits in a column of one fixed width, whatever its label', () => {
    const cols = IDS.map((id) => q(`project-milestone-state-${id}`).parentElement)
    for (const [i, col] of cols.entries()) {
      expect(col).not.toBe(openBtn(IDS[i]))
      expect(classes(col).some((c) => /^w-/.test(c))).toBe(true)
      expect(classes(col)).toContain('flex-none')
    }
    expect(new Set(cols.map((c) => c.getAttribute('class'))).size).toBe(1)
    // the labels differ, the column does not
    expect(new Set(IDS.map((id) => q(`project-milestone-state-${id}`).textContent.trim())).size).toBe(3)
  })

  it('a long name is cut short in the row and keeps its full text on hover', () => {
    const name = nameEl('ms_f')
    expect(classes(name)).toContain('truncate')
    expect(name.getAttribute('title')).toBe(LONG_NAME)
  })
})

describe('#5070 — every other note keeps a short visible word and its sentence on hover', () => {
  const remount = (worst) => {
    w.unmount()
    w = mount(ProjectMilestones, {
      props: { project: { id: 'prj_1', milestones: [milestone('ms_x', 'Reading', { worst, targets: [worst] })], can: { edit: true }, rollup: {} } },
      attachTo: document.body,
    })
  }
  it.each([
    ['none', 'No reading yet', 'No reading yet', target({ actual: null, actual_at: null, freshness: 'never' })],
    ['inactive', 'Agent left', 'Its agent is no longer on the project', target({ agent_inactive: true, actual: null, freshness: 'unknown' })],
    ['unknown', 'Unreadable', "Couldn't read the metric", target({ actual: null, freshness: 'unknown' })],
  ])('%s: "%s" in the row, the full note on hover', (reading, word, sentence, worst) => {
    remount(worst)
    const num = q('project-milestone-number-ms_x')
    expect(num.dataset.reading).toBe(reading)
    expect(q('project-milestone-reading-ms_x').textContent.trim()).toBe(word)
    const titles = [...num.querySelectorAll('[title]')].map((e) => e.getAttribute('title'))
    expect(titles).toContain(`${sentence} · Satisfaction`)
  })
})

describe('#5070 — the layout switches on the list\'s width, not the window\'s', () => {
  it('the list is the size container the rows\' wide layout asks about', () => {
    const list = q('project-milestone-list')
    expect(classes(list)).toContain('[container-type:inline-size]')
    const name = classes(list).find((c) => c.startsWith('[container-name:')).slice('[container-name:'.length, -1)
    // every row-level switch names that container
    const switches = classes(textBlock('ms_d')).concat(classes(q('project-milestone-number-ms_d'))).filter((c) => c.startsWith('[@container'))
    expect(switches.length).toBeGreaterThan(0)
    for (const c of switches) expect(c.startsWith(`[@container_${name}_`)).toBe(true)
  })
})
