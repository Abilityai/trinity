// @vitest-environment jsdom
/**
 * #5070 — a milestone row must keep its name, its freshness word and every
 * part of its reading inside the card at any width.
 *
 * The defect: the reading was a `flex-none` column of three lines beside the
 * name — the value, the metric (`max-w-[12rem]`, left-aligned inside a
 * right-aligned column) and the stale note with no cap. The note set the
 * column's width, so in a narrow list the name got no width at all, the
 * reading ran past the card under Edit, and that row was a line taller than
 * the rest. The state badge was as wide as its label, so the names started at
 * three different x positions. An editable row that suggests "reached" adds a
 * wide attention badge and a "Mark reached" button on the same line, which
 * squeezed the name to nothing even in a wide list.
 *
 * jsdom has no layout engine and evaluates no media or container query, so a
 * mount alone cannot see a layout. This spec does what it CAN do for real, as
 * `agentListLayoutSwitch.spec.js` does (#3465):
 *   1. mounts `ProjectMilestones` and reads the rendered rows (text, titles,
 *      structure), and
 *   2. compiles exactly the rendered classes through the real
 *      `tailwind.config.js` and resolves the cascade per element for a
 *      simulated (window, list) width — source order, `@media`, `@container`
 *      and the dark variant included — so each assertion is about the style
 *      the browser computes, not about a class being spelled somewhere.
 * What it cannot prove is how wide a piece of text renders; those numbers
 * (row heights, name widths, overlaps) are browser measurements in the PR.
 */
import { describe, it, expect, beforeAll, beforeEach, afterEach, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import postcss from 'postcss'
import tailwindcss from 'tailwindcss'
import loadConfig from 'tailwindcss/loadConfig.js'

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

const HERE = dirname(fileURLToPath(import.meta.url))
const REM = 16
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
  // everything at once: a stale reading with a long unit, a long name, and a
  // "reached" suggestion (its attention badge and the Mark reached button)
  milestone('ms_g', `${LONG_NAME} again`, {
    reached_means: 'Every target met for a month.', suggest_reached: true,
    worst: target({ stale: true, freshness: 'stale', unit: 'satisfaction points on the five-point scale' }),
    targets: [target({ stale: true, freshness: 'stale', unit: 'satisfaction points on the five-point scale' })],
  }),
]
// the same, with a second target: the count beside a long unit
const unitT = target({ stale: true, freshness: 'stale', unit: 'satisfaction points on the five-point scale' })
MILESTONES.push(milestone('ms_g2', `${LONG_NAME} once more`, {
  reached_means: 'Every target met for a month.', suggest_reached: true,
  worst: unitT, targets: [unitT, target({ metric: 'res', label: 'Resolution rate', target: 80 })],
}))
const IDS = MILESTONES.map((m) => m.id)

// The widths the PR measures: [window, list] — a phone, a 768 window (the
// list is about 440px there), a 1440 window.
const PHONE = { viewport: 390, list: 341 }
const TABLET = { viewport: 768, list: 439 }
const DESKTOP = { viewport: 1440, list: 958 }

let w
const q = (id) => w.element.querySelector(`[data-testid="${id}"]`)
const openBtn = (id) => q(`project-milestone-open-${id}`)
const li = (id) => q(`project-milestone-${id}`)
const nameEl = (id) => {
  const name = MILESTONES.find((m) => m.id === id).name
  return [...openBtn(id).querySelectorAll('span')].find((s) => s.childElementCount === 0 && s.textContent.trim() === name)
}
// the child of the open button that holds the name
const textBlock = (id) => {
  const btn = openBtn(id)
  let el = nameEl(id)
  while (el.parentElement !== btn) el = el.parentElement
  return el
}
const reading = (id) => q(`project-milestone-number-${id}`)
// The reading's parts. The value is the tabular number; its line holds the
// number and the unit. The other line holds the freshness word and the group
// of the metric and the count, which leads with its own dot.
const parts = (id) => {
  const num = reading(id)
  const value = num.querySelector('.tabular-nums')
  const line1 = value.parentElement
  const unit = value.nextElementSibling
  const wordTag = q(`project-milestone-reading-${id}`)
  const word = wordTag ? wordTag.parentElement : null
  const group = [...num.querySelectorAll('span')].find((s) => s.firstElementChild && s.firstElementChild.getAttribute('aria-hidden') === 'true' && s !== word) || null
  const kids = group ? [...group.children] : []
  const more = kids.find((k) => /\+\d+ more/.test(k.textContent)) || null
  return {
    num, value, line1, unit, word, group, more,
    line2: group && group.parentElement,
    gdot: kids[0] || null,
    metric: kids.find((k, i) => i > 0 && k !== more) || null,
    wdot: word ? word.lastElementChild : null,
  }
}
// what a reader sees as words (decorative separators left out)
const said = (el) => [...el.childNodes].map((n) => (n.nodeType === 3 ? n.textContent : n.nodeType !== 1 || n.getAttribute('aria-hidden') === 'true' ? '' : said(n))).join('')
const needsWrap = (id) => q(`project-milestone-needs-you-${id}`).parentElement
const reachWrap = (id) => q(`project-milestone-reach-${id}`).parentElement

// ---- the cascade ---------------------------------------------------------

let css
async function compile(html) {
  const config = loadConfig(resolve(HERE, '../../tailwind.config.js'))
  const result = await postcss([
    tailwindcss({ ...config, content: [{ raw: html }], corePlugins: { preflight: false } }),
  ]).process('@tailwind utilities;', { from: undefined })
  return result.root
}

const unescape = (s) => s
  .replace(/\\([0-9a-fA-F]{1,6})\s?/g, (_, h) => String.fromCodePoint(parseInt(h, 16)))
  .replace(/\\(.)/g, '$1')

/** Does this at-rule hold for the simulated widths? Unknown shapes throw. */
function atRuleHolds(node, ctx) {
  if (node.name === 'media') {
    const m = node.params.match(/^\(min-width:\s*([\d.]+)px\)$/)
    if (!m) throw new Error(`unmodelled @media ${node.params}`)
    return ctx.viewport >= Number(m[1])
  }
  if (node.name === 'container') {
    const m = node.params.match(/^milestone-list\s+\((?:min-width:\s*([\d.]+)rem|width\s*>=\s*([\d.]+)rem)\)$/)
    if (!m) throw new Error(`unmodelled @container ${node.params}`)
    return ctx.list >= Number(m[1] || m[2]) * REM
  }
  throw new Error(`unmodelled at-rule @${node.name}`)
}

const EXPAND = {
  padding: ['padding-top', 'padding-right', 'padding-bottom', 'padding-left'],
  margin: ['margin-top', 'margin-right', 'margin-bottom', 'margin-left'],
}
function setDecl(out, prop, value) {
  if (EXPAND[prop]) {
    const v = value.split(/\s+/)
    const four = [v[0], v[1] ?? v[0], v[2] ?? v[0], v[3] ?? v[1] ?? v[0]]
    EXPAND[prop].forEach((p, i) => { out[p] = four[i] })
  } else if (prop === 'flex') {
    const v = value === 'none' ? ['0', '0', 'auto'] : value.split(/\s+/)
    out['flex-grow'] = v[0]; out['flex-shrink'] = v[1]; out['flex-basis'] = v[2]
  } else out[prop] = value
}

/**
 * The declarations an element computes from its own utility classes, for a
 * (window, list, theme): every utility here is one class (equal specificity),
 * so the last matching rule in source order whose conditions hold wins.
 * Hover / focus states never hold.
 */
let rules
function index() {
  rules = []
  css.walkRules((rule) => {
    const at = []
    for (let p = rule.parent; p && p.type === 'atrule'; p = p.parent) at.push(p)
    const decls = []
    rule.walkDecls((d) => decls.push([d.prop, d.value]))
    for (const sel of rule.selectors) {
      const dark = sel.endsWith(':is(.dark *)')
      const bare = dark ? sel.slice(0, -':is(.dark *)'.length) : sel
      if (!bare.startsWith('.')) continue
      rules.push({ cls: unescape(bare.slice(1)), dark, at, decls })
    }
  })
}
function styleOf(el, ctx = DESKTOP) {
  const classes = new Set(el.classList)
  const out = {}
  for (const r of rules) {
    if (!classes.has(r.cls)) continue
    if (r.dark && !ctx.dark) continue
    if (!r.at.every((a) => atRuleHolds(a, ctx))) continue
    for (const [prop, value] of r.decls) setDecl(out, prop, value)
  }
  return out
}
const rem = (v) => {
  if (v === undefined) return undefined
  const m = String(v).match(/^(-?[\d.]+)(rem|px)$/)
  if (!m) return String(v) === '0' ? 0 : NaN
  return m[2] === 'rem' ? Number(m[1]) : Number(m[1]) / REM
}
const lineHeight = (el, ctx) => {
  for (let p = el; p; p = p.parentElement) { const lh = styleOf(p, ctx)['line-height']; if (lh) return rem(lh) }
  return NaN
}
const inkOf = (el, ctx) => {
  for (let p = el; p; p = p.parentElement) { const c = styleOf(p, ctx).color; if (c) return c }
  return 'inherit'
}

function mountRows(milestones = MILESTONES) {
  return mount(ProjectMilestones, {
    props: { project: { id: 'prj_1', milestones, can: { edit: true, contribute: true }, rollup: {} }, myEmail: 'eva@example.com' },
    attachTo: document.body,
  })
}

beforeAll(async () => {
  setActivePinia(createPinia())
  const probe = mountRows()
  css = await compile(probe.html())
  index()
  probe.unmount()
}, 60000)
beforeEach(() => {
  document.body.innerHTML = ''
  setActivePinia(createPinia())
  w = mountRows()
})
afterEach(() => w.unmount())

// ---- what the row says ---------------------------------------------------

describe('#5070 — the reading says less, and nothing is lost', () => {
  it('the stale row shows "Stale", the number and "Satisfaction · +1 more", not the sentence', () => {
    const num = reading('ms_d')
    expect(num.dataset.reading).toBe('stale')
    const text = num.textContent.replace(/\s+/g, ' ')
    expect(text).toMatch(/4\.1 ≥ 4\.5/)
    expect(q('project-milestone-reading-ms_d').textContent.trim()).toBe('Stale')
    expect(said(parts('ms_d').metric).trim()).toBe('Satisfaction')
    expect(said(parts('ms_d').more).trim()).toBe('+1 more')
    // the long sentence is not drawn: it would set the column's width again
    expect(text).not.toContain('over twice its cadence')
  })

  it('hovering the word, the metric or the count gives the whole sentence with the metric and the count', () => {
    const { word, metric, more } = parts('ms_d')
    for (const el of [word, metric, more]) expect(el.getAttribute('title')).toBe(`${STALE_SENTENCE} · Satisfaction · +1 more`)
  })

  it('the value reads as one phrase, its unit after a space that is drawn', () => {
    const { line1, value, unit } = parts('ms_g')
    expect(line1.textContent.trim()).toBe('4.1 ≥ 4.5 satisfaction points on the five-point scale')
    expect(value.textContent).toBe('4.1 ≥ 4.5')
    expect(unit.textContent).toBe(' satisfaction points on the five-point scale')
    // the unit is an item of its own, so its leading space only shows if it is kept
    for (const ctx of [PHONE, DESKTOP]) expect(styleOf(unit, ctx)['white-space']).toBe('pre')
    expect(parts('ms_d').line1.textContent.trim()).toBe('4.1 ≥ 4.5')
  })

  it('hovering the value or the unit gives the whole reading, unit and time included', () => {
    const { value, unit } = parts('ms_g')
    expect(unit.getAttribute('title')).toBe(value.getAttribute('title'))
    expect(value.getAttribute('title')).toMatch(/^4\.1 ≥ 4\.5 satisfaction points on the five-point scale · Measured \S/)
    expect(parts('ms_d').value.getAttribute('title')).toMatch(/^4\.1 ≥ 4\.5 · Measured \S/)
  })

  it('the stale number is still greyed (never drawn as current), a current one is not', () => {
    for (const dark of [false, true]) {
      expect(inkOf(parts('ms_d').value, { ...DESKTOP, dark })).not.toBe(inkOf(parts('ms_e').value, { ...DESKTOP, dark }))
      expect(inkOf(parts('ms_d').value, { ...DESKTOP, dark })).toBe(inkOf(parts('ms_d').metric, { ...DESKTOP, dark }))
    }
  })

  it('the word, the unit, the count and the separators share the reading\'s secondary ink, in both themes', () => {
    const { word, wdot, gdot, metric, more } = parts('ms_d')
    for (const dark of [false, true]) {
      const ink = inkOf(metric, { ...DESKTOP, dark })
      expect(ink).toMatch(/rgb/)
      for (const el of [word, wdot, gdot, more, parts('ms_g').unit]) expect(inkOf(el, { ...DESKTOP, dark })).toBe(ink)
    }
  })

  it('the relation and the target read in the secondary ink, after the value in its own', () => {
    const { value, metric } = parts('ms_e')
    const rel = value.firstElementChild
    expect(rel.textContent).toBe('≥ 10')
    for (const dark of [false, true]) {
      const ctx = { ...DESKTOP, dark }
      expect(inkOf(rel, ctx)).toBe(inkOf(metric, ctx))
      expect(inkOf(rel, ctx)).not.toBe(inkOf(value, ctx))
    }
  })

  it('every separator dot has room on both sides, and the group\'s dot sits centred in its slot', () => {
    const { wdot, gdot, more } = parts('ms_d')
    const mdot = more.firstElementChild
    expect(mdot.getAttribute('aria-hidden')).toBe('true')
    for (const ctx of [PHONE, DESKTOP]) {
      for (const dot of [wdot, mdot]) {
        expect(rem(styleOf(dot, ctx)['padding-left'])).toBeGreaterThan(0)
        expect(rem(styleOf(dot, ctx)['padding-right'])).toBeGreaterThan(0)
      }
    }
    expect(styleOf(gdot, PHONE)['text-align']).toBe('center')
  })

  it('a current reading with one target shows its metric and no state word or "more"', () => {
    const num = reading('ms_e')
    expect(num.dataset.reading).toBe('current')
    expect(num.textContent).toContain('Design partners')
    expect(num.textContent).not.toMatch(/more|Stale/)
    expect(q('project-milestone-reading-ms_e')).toBeNull()
    expect(parts('ms_e').metric.getAttribute('title')).toBe('Design partners')
  })

  it('a row without a target has no reading at all', () => {
    for (const id of ['ms_a', 'ms_b', 'ms_c', 'ms_f']) expect(reading(id)).toBeNull()
  })

  it('a long name is cut short in the row and keeps its full text on hover', () => {
    const name = nameEl('ms_f')
    expect(styleOf(name, PHONE)['text-overflow']).toBe('ellipsis')
    expect(name.getAttribute('title')).toBe(LONG_NAME)
  })
})

describe('#5070 — every other note keeps a short visible word and its sentence on hover', () => {
  it.each([
    ['none', 'No reading yet', 'No reading yet', target({ actual: null, actual_at: null, freshness: 'never' })],
    ['inactive', 'Agent left', 'Its agent is no longer on the project', target({ agent_inactive: true, actual: null, freshness: 'unknown' })],
    ['unknown', 'Unreadable', "Couldn't read the metric", target({ actual: null, freshness: 'unknown' })],
  ])('%s: "%s" in the row, the full note on hover', (kind, word, sentence, worst) => {
    w.unmount()
    w = mountRows([milestone('ms_x', 'Reading', { worst, targets: [worst] })])
    expect(reading('ms_x').dataset.reading).toBe(kind)
    expect(q('project-milestone-reading-ms_x').textContent.trim()).toBe(word)
    expect(parts('ms_x').word.getAttribute('title')).toBe(`${sentence} · Satisfaction`)
  })
})

// ---- the layout ----------------------------------------------------------

describe('#5070 — the row follows the list\'s width, not the window\'s', () => {
  it('the list is the size container every switch asks about', () => {
    const s = styleOf(q('project-milestone-list'))
    expect(s['container-type']).toBe('inline-size')
    expect(s['container-name']).toBe('milestone-list')
  })

  it('the reading moves beside the name at exactly 40rem of list', () => {
    expect(styleOf(reading('ms_d'), { viewport: 768, list: 639 }).display).toBe('flex')
    expect(styleOf(reading('ms_d'), { viewport: 768, list: 640 }).display).toBe('grid')
    // a 1440 window's list is beside-the-name; a 768 window's is stacked
    expect(styleOf(reading('ms_d'), DESKTOP).display).toBe('grid')
    expect(styleOf(reading('ms_d'), TABLET).display).toBe('flex')
  })

  it('the attention badge and Mark reached join the row\'s line at exactly 58rem of list', () => {
    expect(styleOf(needsWrap('ms_g'), { viewport: 1440, list: 927 })['flex-basis']).toBe('100%')
    expect(styleOf(needsWrap('ms_g'), { viewport: 1440, list: 928 })['flex-basis']).toBe('auto')
    // Mark reached: below, the row button takes its own line; from 58rem they share one
    expect(styleOf(openBtn('ms_g'), { viewport: 1440, list: 927 })['flex-basis']).toBe('100%')
    expect(styleOf(openBtn('ms_g'), { viewport: 1440, list: 928 })['flex-basis']).toBe('0px')
    expect(styleOf(reachWrap('ms_g'), { viewport: 1440, list: 927 }).display).toBe('grid')
    expect(styleOf(reachWrap('ms_g'), { viewport: 1440, list: 928 })['flex-basis']).toBe('auto')
  })
})

describe('#5070 — names on one vertical line', () => {
  it('every state badge sits in a column of one fixed width (6rem), whatever its label', () => {
    for (const ctx of [PHONE, TABLET, DESKTOP]) {
      const cols = IDS.map((id) => q(`project-milestone-state-${id}`).parentElement)
      for (const [i, col] of cols.entries()) {
        expect(col.parentElement).toBe(openBtn(IDS[i]))
        const s = styleOf(col, ctx)
        expect(s.display).toBe('flex')
        expect(rem(s.width)).toBe(6)
        expect(s['flex-shrink']).toBe('0')
      }
    }
    // the labels differ, the column does not
    expect(new Set(IDS.map((id) => q(`project-milestone-state-${id}`).textContent.trim())).size).toBe(3)
  })
})

describe('#5070 — rows of one height', () => {
  it('stacked (below 40rem): every row reserves the name, its second line and the reading line', () => {
    for (const ctx of [PHONE, TABLET]) {
      const s = styleOf(textBlock('ms_d'), ctx)
      expect(s.display).toBe('grid')
      expect(s['grid-template-columns']).toBe('minmax(0,1fr)')
      // rows without a reading sit centred in the same height
      expect(s['align-content']).toBe('center')
      const lines = lineHeight(nameEl('ms_d'), ctx) + lineHeight(nameEl('ms_d').nextElementSibling, ctx) + lineHeight(reading('ms_d'), ctx)
      expect(lines).toBe(3.25)
      expect(rem(s['min-height'])).toBe(lines)
    }
  })

  it('side by side (from 40rem): every row reserves two lines, the taller of name and reading', () => {
    const s = styleOf(textBlock('ms_d'), DESKTOP)
    expect(s.display).toBe('grid')
    expect(s['grid-template-columns']).toBe('minmax(0,1fr) auto')
    expect(s['align-items']).toBe('center')
    expect(rem(s['column-gap'])).toBe(0.75)
    const nameLines = lineHeight(nameEl('ms_d'), DESKTOP) + lineHeight(nameEl('ms_d').nextElementSibling, DESKTOP)
    const readingLines = lineHeight(parts('ms_d').value, DESKTOP) + lineHeight(parts('ms_d').metric, DESKTOP)
    expect(nameLines).toBe(2.25)
    expect(readingLines).toBe(2.25)
    expect(rem(s['min-height'])).toBe(Math.max(nameLines, readingLines))
  })

  it('the reservation is the same for every row, with or without a reading or a second line', () => {
    for (const ctx of [PHONE, DESKTOP]) {
      const heights = IDS.map((id) => styleOf(textBlock(id), ctx)['min-height'])
      expect(new Set(heights).size).toBe(1)
    }
  })

  it('the name and its second line are one grid item; the reading is the other', () => {
    for (const id of ['ms_d', 'ms_e', 'ms_g']) {
      const kids = [...textBlock(id).children]
      expect(kids).toHaveLength(2)
      expect(kids[0].contains(nameEl(id))).toBe(true)
      expect(kids[1]).toBe(reading(id))
    }
  })
})

describe('#5070 — the reading only takes width the name can spare', () => {
  it('the reading sits in the name\'s column, which can shrink to the row', () => {
    for (const id of ['ms_d', 'ms_e', 'ms_g']) {
      const s = styleOf(textBlock(id), PHONE)
      expect(textBlock(id).contains(reading(id))).toBe(true)
      expect(rem(s['min-width'])).toBe(0)
      expect(s['flex-grow']).toBe('1')
      expect(styleOf(reading(id), PHONE)['min-width']).toBe('0px')
    }
  })

  it('stacked: one baseline-aligned line that wraps — the word first, then the number and its unit, then the metric with the count', () => {
    for (const ctx of [PHONE, TABLET]) {
      const { num, line1, line2, value, unit, word, group, gdot, metric, more } = parts('ms_g')
      const s = styleOf(num, ctx)
      expect(s.display).toBe('flex')
      expect(s['flex-wrap']).toBe('wrap')
      expect(s['align-items']).toBe('baseline')
      expect(rem(s['font-size'])).toBe(0.75)
      // both lines dissolve: the word, the number, the unit and the group are the line's own items
      expect(styleOf(line1, ctx).display).toBe('contents')
      expect(styleOf(line2, ctx).display).toBe('contents')
      const o = (el) => Number(styleOf(el, ctx).order ?? 0)
      expect(o(word)).toBeLessThan(o(value))
      expect(o(value)).toBe(o(group))
      // the word breaks inside itself only when it alone is wider than the column
      expect(styleOf(word, ctx)['overflow-wrap']).toBe('anywhere')
      // the group leads with its own dot; the metric is cut inside it, the count is not
      expect(gdot.getAttribute('aria-hidden')).toBe('true')
      expect(styleOf(group, ctx).display).toBe('flex')
      expect(styleOf(metric, ctx)['text-overflow']).toBe('ellipsis')
      expect(more).toBeNull()
      expect(styleOf(parts('ms_d').more, ctx)['flex-shrink']).toBe('0')
      expect(unit).not.toBeNull()
    }
  })

  it('beside the name: two right-aligned lines, as wide as they need up to 12rem', () => {
    const { num, line1, line2, value, unit, word, group, gdot, metric, more } = parts('ms_d')
    const s = styleOf(num, DESKTOP)
    expect(s.display).toBe('grid')
    expect(s['grid-template-columns']).toBe('fit-content(12rem)')
    expect(s.overflow).toBe('visible')
    // line 1: the number (and the unit), right-aligned in the larger type
    expect(styleOf(line1, DESKTOP).display).toBe('flex')
    expect(styleOf(line1, DESKTOP)['justify-content']).toBe('flex-end')
    expect(rem(styleOf(line1, DESKTOP)['font-size'])).toBe(0.875)
    expect(styleOf(value, DESKTOP)['white-space']).toBe('nowrap')
    expect(rem(styleOf(value, DESKTOP)['margin-right'])).toBe(0)
    // line 2: the word, then the metric and the count, right-aligned
    expect(styleOf(line2, DESKTOP).display).toBe('flex')
    expect(styleOf(line2, DESKTOP)['justify-content']).toBe('flex-end')
    expect(styleOf(line2, DESKTOP)['min-width']).toBe('0px')
    expect(styleOf(word, DESKTOP).order).toBe('0')
    expect(rem(styleOf(group, DESKTOP)['margin-left'])).toBe(0)
    // the group's own dot goes: the word's dot already separates
    expect(styleOf(gdot, DESKTOP).display).toBe('none')
    expect(styleOf(word.lastElementChild, DESKTOP).display).toBeUndefined()
    expect(styleOf(metric, DESKTOP)['text-overflow']).toBe('ellipsis')
    expect(styleOf(more, DESKTOP)['flex-shrink']).toBe('0')
    expect(unit).toBeNull()
    expect(rem(styleOf(parts('ms_g').unit, DESKTOP)['margin-right'])).toBe(0)
  })

  it('the Edit button stays outside the row\'s opening button (it never shares its width)', () => {
    for (const id of IDS) expect(openBtn(id).contains(q(`project-milestone-edit-${id}`))).toBe(false)
  })
})

describe('#5070 — attention badge and Mark reached never share the name\'s line in a narrow list', () => {
  it('below 58rem the attention badge takes a line of its own, starting under the name', () => {
    for (const ctx of [PHONE, TABLET, { viewport: 1024, list: 700 }]) {
      const btn = styleOf(openBtn('ms_g'), ctx)
      expect(btn['flex-wrap']).toBe('wrap')
      expect(rem(btn['column-gap'])).toBe(0.75)
      expect(rem(btn['row-gap'])).toBe(0.25)
      const s = styleOf(needsWrap('ms_g'), ctx)
      expect(s['flex-basis']).toBe('100%')
      // with room, it starts on the name's line: the badge column and the gap
      const badgeCol = rem(styleOf(q('project-milestone-state-ms_g').parentElement, ctx).width)
      expect(s['grid-template-columns']).toBe(`minmax(0,${badgeCol + rem(btn['column-gap'])}rem) auto`)
    }
  })

  it('from 58rem both sit on the row\'s line, at their own width', () => {
    const n = styleOf(needsWrap('ms_g'), DESKTOP)
    expect(n['flex-shrink']).toBe('0')
    // no indent track: the badge is the wrapper's only content
    expect(n.display).toBe('block')
    const r = styleOf(reachWrap('ms_g'), DESKTOP)
    expect(r['flex-shrink']).toBe('0')
    // no indent track
    expect(r.display).toBe('block')
  })

  it('the attention badge stays inside the row button; Mark reached stays outside it', () => {
    expect(openBtn('ms_g').contains(q('project-milestone-needs-you-ms_g'))).toBe(true)
    expect(openBtn('ms_g').contains(q('project-milestone-reach-ms_g'))).toBe(false)
    expect(q('project-milestone-needs-you-ms_g').textContent).toContain('Targets met')
  })
})

// ---- what gives way first --------------------------------------------------

// Does anything between `el` and its reading cut its content short?
const clipped = (el, ctx) => {
  const num = el.closest('[data-testid^="project-milestone-number-"]')
  for (let p = el; p && p !== num; p = p.parentElement) {
    const s = styleOf(p, ctx)
    if (s.display !== 'contents' && (s.overflow === 'hidden' || s['text-overflow'] === 'ellipsis')) return true
  }
  return false
}
const WIDTHS = [PHONE, TABLET, { viewport: 1024, list: 700 }, DESKTOP]

describe('#5070 — the count of other targets is never cut', () => {
  it('"+1 more" is an element of its own that never shrinks, wraps or clips, at every width', () => {
    for (const id of ['ms_d', 'ms_g2']) {
      const { more } = parts(id)
      expect(more).not.toBeNull()
      expect(said(more).trim()).toBe('+1 more')
      for (const ctx of WIDTHS) {
        expect(styleOf(more, ctx)['flex-shrink']).toBe('0')
        expect(styleOf(more, ctx)['white-space']).toBe('nowrap')
        expect(clipped(more, ctx)).toBe(false)
      }
    }
  })

  it('the metric no longer carries the count, so cutting the metric cannot cut it', () => {
    expect(said(parts('ms_d').metric)).not.toMatch(/more/)
    expect(parts('ms_d').metric.contains(parts('ms_d').more)).toBe(false)
  })

  it('a reading with one target has no count', () => {
    expect(parts('ms_e').more).toBeNull()
  })
})

describe('#5070 — the number is never cut', () => {
  it('the number is never cut short, at every width', () => {
    for (const id of ['ms_d', 'ms_e', 'ms_g']) for (const ctx of WIDTHS) expect(clipped(parts(id).value, ctx)).toBe(false)
  })

  it('stacked: the number keeps its width; it wraps at its spaces only in a column narrower than itself', () => {
    for (const ctx of [PHONE, TABLET]) {
      const s = styleOf(parts('ms_g').value, ctx)
      expect(s['flex-basis']).toBeUndefined()
      // auto: never narrower than its longest word
      expect(s['min-width']).toBeUndefined()
      expect(s['white-space']).toBeUndefined()
    }
  })

  it('stacked: the unit takes only what the rest of the line leaves', () => {
    for (const ctx of [PHONE, TABLET]) {
      const s = styleOf(parts('ms_g').unit, ctx)
      expect(s['flex-basis']).toBe('0px')
      expect(Number(s['flex-grow'])).toBeGreaterThan(0)
      expect(s['max-width']).toBe('max-content')
      expect(s['min-width']).toBe('0px')
      expect(s['text-overflow']).toBe('ellipsis')
    }
  })

  it('stacked: the metric and the count move to a next line together when they do not fit whole', () => {
    for (const ctx of [PHONE, TABLET]) {
      const { num, group, gdot, metric } = parts('ms_g')
      expect(styleOf(num, ctx)['flex-wrap']).toBe('wrap')
      // the group is sized by its content (so it wraps whole) and shrinks only when alone on a line
      expect(styleOf(group, ctx)['flex-basis']).toBeUndefined()
      expect(styleOf(group, ctx)['min-width']).toBe('0px')
      expect(styleOf(metric, ctx)['min-width']).toBe('0px')
      // its dot hangs out of the group's start; the reading clips it when the group starts a line ...
      const dot = rem(styleOf(gdot, ctx).width)
      expect(dot).toBeGreaterThan(0)
      expect(styleOf(gdot, ctx)['flex-shrink']).toBe('0')
      expect(rem(styleOf(group, ctx)['margin-left'])).toBe(-dot)
      expect(styleOf(num, ctx).overflow).toBe('hidden')
      // ... and the item before the group leaves exactly that room when they share a line
      for (const id of ['ms_d', 'ms_g']) {
        const p = parts(id)
        expect(rem(styleOf(p.unit || p.value, ctx)['margin-right'])).toBe(dot)
      }
      expect(rem(styleOf(parts('ms_g').value, ctx)['margin-right'] ?? '0')).toBe(0)
    }
  })

  it('beside the name: the reading is never narrower than the number, and is capped at 12rem otherwise', () => {
    for (const ctx of [{ viewport: 1024, list: 700 }, DESKTOP]) {
      const { num, line1, value, unit } = parts('ms_g')
      const s = styleOf(num, ctx)
      // fit-content: as wide as its lines up to 12rem, but never below its items' minimum
      expect(s['grid-template-columns']).toBe('fit-content(12rem)')
      expect(s['max-width']).toBeUndefined()
      // the number's line keeps its content minimum, which is the number alone:
      // the unit adds nothing to it and only fills what the reading already has
      expect(styleOf(line1, ctx)['min-width']).toBeUndefined()
      expect(styleOf(value, ctx)['white-space']).toBe('nowrap')
      expect(rem(styleOf(unit, ctx).width)).toBe(0)
      expect(styleOf(unit, ctx)['flex-basis']).toBe('0px')
    }
  })
})

describe('#5070 — nothing in the row is wider than a 320px window', () => {
  const NARROW = { viewport: 320, list: 271 }
  it('below 58rem the attention badge\'s indent gives way before the badge does', () => {
    for (const ctx of [NARROW, PHONE, TABLET]) {
      const s = styleOf(needsWrap('ms_g'), ctx)
      expect(s.display).toBe('grid')
      // the indent is a track that can shrink to nothing; the badge keeps its own width
      expect(s['grid-template-columns']).toMatch(/^minmax\(0,[\d.]+rem\) auto$/)
      // flex-start in a grid is start: tracks keep their size instead of stretching
      expect(s['justify-content']).toBe('flex-start')
      expect(s['padding-left']).toBeUndefined()
      expect(styleOf(q('project-milestone-needs-you-ms_g'), ctx)['grid-column-start']).toBe('2')
    }
  })
})

describe('#5070 — tab order is the order you see', () => {
  const ALL = [{ viewport: 320, list: 271 }, PHONE, TABLET, { viewport: 1024, list: 700 }, DESKTOP]
  it('no control or control wrapper in a row is drawn out of its source order, at any width', () => {
    for (const id of IDS) for (const ctx of ALL) {
      for (const kid of li(id).children) expect(Number(styleOf(kid, ctx).order ?? 0)).toBe(0)
    }
  })

  it('Mark reached comes before Edit in the source', () => {
    const kids = [...li('ms_g').children]
    expect(kids.indexOf(reachWrap('ms_g'))).toBeLessThan(kids.indexOf(q('project-milestone-edit-ms_g')))
  })

  it('below 58rem the row button takes the first line, so Mark reached and Edit share the next one in that order', () => {
    for (const ctx of [{ viewport: 320, list: 271 }, PHONE, TABLET, { viewport: 1024, list: 700 }]) {
      const row = styleOf(li('ms_g'), ctx)
      expect(row.display).toBe('flex')
      expect(row['flex-wrap']).toBe('wrap')
      expect(row['align-items']).toBe('center')
      expect(rem(row['column-gap'])).toBe(0.5)
      expect(rem(row['padding-right'])).toBe(0.5)
      expect(styleOf(openBtn('ms_g'), ctx)['flex-basis']).toBe('100%')
      expect(styleOf(reachWrap('ms_g'), ctx)['flex-grow']).toBe('1')
      // the row's bottom padding matches the button's top padding
      expect(rem(styleOf(li('ms_g'), ctx)['padding-bottom'])).toBe(rem(styleOf(openBtn('ms_g'), ctx)['padding-top']))
      // a row without Mark reached keeps Edit beside the button
      expect(styleOf(openBtn('ms_d'), ctx)['flex-basis']).toBe('0px')
      expect(styleOf(li('ms_d'), ctx)['padding-bottom']).toBeUndefined()
    }
  })

  it('below 58rem Mark reached starts under the name when there is room, and its indent gives way first', () => {
    for (const ctx of [{ viewport: 320, list: 271 }, PHONE, TABLET]) {
      const s = styleOf(reachWrap('ms_g'), ctx)
      const btn = styleOf(openBtn('ms_g'), ctx)
      const badgeCol = rem(styleOf(q('project-milestone-state-ms_g').parentElement, ctx).width)
      expect(s.display).toBe('grid')
      expect(s['grid-template-columns']).toBe(`minmax(0,${rem(btn['padding-left']) + badgeCol + rem(btn['column-gap'])}rem) auto`)
      expect(s['justify-content']).toBe('flex-start')
      expect(styleOf(q('project-milestone-reach-ms_g'), ctx)['grid-column-start']).toBe('2')
    }
  })

  it('from 58rem the row button shares the line with Mark reached and Edit again', () => {
    expect(styleOf(openBtn('ms_g'), DESKTOP)['flex-basis']).toBe('0px')
    expect(styleOf(reachWrap('ms_g'), DESKTOP).display).toBe('block')
    expect(styleOf(reachWrap('ms_g'), DESKTOP)['flex-shrink']).toBe('0')
    expect(rem(styleOf(li('ms_g'), DESKTOP)['padding-bottom'])).toBe(0)
  })
})

describe('#5070 — the tasks count follows the list, not the window', () => {
  it('shows from exactly 27rem of list, whatever the window', () => {
    const tasks = q('project-milestone-tasks-ms_d')
    expect(styleOf(tasks, { viewport: 640, list: 351 }).display).toBe('none')
    expect(styleOf(tasks, { viewport: 1440, list: 431 }).display).toBe('none')
    expect(styleOf(tasks, { viewport: 390, list: 432 }).display).toBe('block')
    expect(styleOf(tasks, TABLET).display).toBe('block')
    expect(styleOf(tasks, PHONE).display).toBe('none')
  })

  it('is one fixed, right-aligned column of small tabular figures in its own ink, in both themes', () => {
    const tasks = q('project-milestone-tasks-ms_d')
    const s = styleOf(tasks, TABLET)
    expect(rem(s.width)).toBe(7)
    expect(s['flex-shrink']).toBe('0')
    expect(s['text-align']).toBe('right')
    expect(rem(s['font-size'])).toBe(0.75)
    expect(s['--tw-numeric-spacing']).toBe('tabular-nums')
    const light = inkOf(tasks, TABLET), dark = inkOf(tasks, { ...TABLET, dark: true })
    expect(light).toMatch(/rgb/)
    expect(dark).toMatch(/rgb/)
    expect(light).not.toBe(dark)
    for (const d of [false, true]) expect(inkOf(tasks, { ...TABLET, dark: d })).not.toBe(inkOf(parts('ms_d').metric, { ...TABLET, dark: d }))
  })
})

describe('#5070 — a word wider than its column breaks instead of being cut', () => {
  it('stacked: the freshness word and the number may break inside a word, but only when it alone does not fit', () => {
    for (const ctx of [{ viewport: 320, list: 271 }, PHONE, TABLET]) {
      const { word, value } = parts('ms_d')
      for (const el of [word, value]) {
        const s = styleOf(el, ctx)
        expect(s['overflow-wrap']).toBe('anywhere')
        expect(s['white-space']).toBeUndefined()
        expect(s['min-width']).toBeUndefined()
        expect(s['flex-basis']).toBeUndefined()
        expect(clipped(el, ctx)).toBe(false)
      }
    }
  })

  it('beside the name: the word and the number stay on one line', () => {
    const { word, value } = parts('ms_d')
    for (const el of [word, value]) expect(styleOf(el, DESKTOP)['white-space']).toBe('nowrap')
    expect(styleOf(word, DESKTOP)['flex-shrink']).toBe('0')
  })
})

describe('#5070 — every switch in the row sits on its breakpoint', () => {
  // Every style of every element in every row, for one list width.
  const snapshot = (list) => JSON.stringify([...q('project-milestone-list').querySelectorAll('*')].map((el) => styleOf(el, { viewport: 1440, list })))
  const BANDS = [[271, 431], [432, 639], [640, 927], [928, 1200]]
  it('nothing changes inside a band (27rem, 40rem, 58rem), and something changes at each edge', () => {
    for (const [lo, hi] of BANDS) {
      const ref = snapshot(hi)
      for (let w = lo; w < hi; w += 4) expect(snapshot(w), `list ${w}px vs ${hi}px`).toBe(ref)
    }
    for (const edge of [432, 640, 928]) expect(snapshot(edge - 1)).not.toBe(snapshot(edge))
  })
})

describe('#5070 — a row without a reading gives its name the whole column', () => {
  it('from 40rem only a row with a reading has the second column and its gap', () => {
    for (const ctx of [{ viewport: 1024, list: 640 }, { viewport: 1024, list: 700 }, DESKTOP]) {
      for (const id of ['ms_a', 'ms_b', 'ms_c', 'ms_f']) {
        const s = styleOf(textBlock(id), ctx)
        expect(s['grid-template-columns']).toBe('minmax(0,1fr)')
        expect(s['column-gap']).toBeUndefined()
      }
      for (const id of ['ms_d', 'ms_e', 'ms_g']) {
        const s = styleOf(textBlock(id), ctx)
        expect(s['grid-template-columns']).toBe('minmax(0,1fr) auto')
        expect(rem(s['column-gap'])).toBe(0.75)
      }
    }
  })
})

describe('#5070 — one class per property', () => {
  it('no element in the list sets one CSS property from two classes under the same condition', () => {
    const clashes = []
    for (const el of q('project-milestone-list').querySelectorAll('*')) {
      const classes = new Set(el.classList)
      const seen = new Map()
      for (const r of rules) {
        if (!classes.has(r.cls)) continue
        const cond = `${r.dark}|${r.at.map((a) => `${a.name} ${a.params}`).join('&')}`
        const longhands = r.decls.flatMap(([prop]) => (prop === 'flex' ? ['flex-grow', 'flex-shrink', 'flex-basis'] : EXPAND[prop] || [prop]))
        for (const prop of longhands) {
          // Tailwind's transition-* writes a default duration and easing that duration-* / ease-*
          // are made to override (the BaseButton primitive): a designed default, not a clash.
          if (prop === 'transition-duration' || prop === 'transition-timing-function') continue
          const key = `${cond}|${prop}`
          const prev = seen.get(key)
          if (prev && prev !== r.cls) clashes.push(`${el.getAttribute('data-testid') || el.tagName}: ${prev} vs ${r.cls} (${prop})`)
          seen.set(key, r.cls)
        }
      }
    }
    expect([...new Set(clashes)]).toEqual([])
  })
})
