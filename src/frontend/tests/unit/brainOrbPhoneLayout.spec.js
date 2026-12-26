// @vitest-environment jsdom
/**
 * Abilityai/trinity#5071 — the Brain Orb's ambient (watch-only) view at phone width.
 *
 * The orb is a static page under public/brain-orb/ (index.html + styles.css +
 * orb-trinity.css). vitest cannot run it (WebGL at module top level) and jsdom does
 * no layout, so this spec loads the REAL markup and the REAL two stylesheets and
 * resolves the cascade itself — media queries by viewport width, selector matching
 * by the DOM (`Element.matches`), specificity, !important, source order — to read
 * the value each property takes at a given width (inline styles and user-action states
 * included). What it asserts is what a person on a phone meets:
 *   - the "ambient" control is a real button, and at 390 / 760 px it is shown, 44 × 44 px
 *     and in the bottom-right corner, even after the legend was dragged or closed on a
 *     wide screen (it sat inside #controls, which is display:none under 760 px);
 *   - in ambient mode at 390 / 760 px every panel is an in-flow grid item in a cell of its
 *     own, in rows that grow with their content, and a long agent name ends in an
 *     ellipsis at every width;
 *   - at 761 / 1440 px the wide layout is unchanged.
 * SOURCE-DERIVED, and what that leaves out: these are values computed from the two
 * stylesheets, not a layout. jsdom lays nothing out, so text widths, wrapping and the
 * actual glyph boxes are measured in a real browser (the PR's numbers) and by
 * e2e/brain-orb-ambient.spec.js. Spacing sizes (margins, paddings) are left to those.
 */
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { afterEach, beforeAll, beforeEach, describe, expect, it } from 'vitest'
import postcss from 'postcss'
import selectorParser from 'postcss-selector-parser'
import { showAgentName } from '../../public/brain-orb/orb-view.js'

const ORB = resolve(__dirname, '../../public/brain-orb')
const HTML = readFileSync(`${ORB}/index.html`, 'utf8')
// the order index.html links them in
const SHEETS = ['styles.css', 'orb-trinity.css'].map((f) => postcss.parse(readFileSync(`${ORB}/${f}`, 'utf8')))

// `pointer` is the primary pointer the page is seen with: 'fine' (a mouse) or 'coarse' (touch).
// `height` defaults to a tall window, so a width alone reads as a phone held upright.
function mediaMatches(params, width, pointer = 'fine', height = 1000) {
  return params.split(/\band\b/).map((s) => s.trim()).filter(Boolean).every((p) => {
    let m = p.match(/^\(\s*pointer\s*:\s*(fine|coarse|none)\s*\)$/)
    if (m) return pointer === m[1]
    m = p.match(/^\(\s*orientation\s*:\s*(portrait|landscape)\s*\)$/)
    if (m) return (height >= width ? 'portrait' : 'landscape') === m[1]   // CSS: portrait when height >= width
    m = p.match(/^\(\s*max-width\s*:\s*([\d.]+)px\s*\)$/)
    if (m) return width <= +m[1]
    m = p.match(/^\(\s*min-width\s*:\s*([\d.]+)px\s*\)$/)
    if (m) return width >= +m[1]
    m = p.match(/^\(\s*max-height\s*:\s*([\d.]+)px\s*\)$/)
    if (m) return height <= +m[1]
    if (/^(screen|all)$/.test(p)) return true
    throw new Error(`media query this spec does not model: ${p}`)
  })
}

function specificity(sel) {
  let a = 0, b = 0, c = 0
  selectorParser((root) => {
    root.walk((n) => {
      if (n.type === 'id') a++
      else if (n.type === 'class' || n.type === 'attribute') b++
      else if (n.type === 'pseudo') { if (!/^:(not|is|has)$/.test(n.value)) b++ }   // :not()/:is()/:has() count their argument, walked below
      else if (n.type === 'tag') c++
    })
  }).processSync(sel)
  return [a, b, c]
}

const SIDES = { top: 0, right: 1, bottom: 2, left: 3 }
// the value a declaration gives `prop`, or undefined when it does not set it
function declValue(d, prop) {
  if (d.prop === prop) return d.value
  if (d.prop === 'inset' && prop in SIDES) { const v = d.value.split(/\s+/); return v.length === 4 ? v[SIDES[prop]] : v[[0, 1, 2, 1][SIDES[prop]] % v.length] }
  return undefined
}

// Every style rule of both sheets, flattened once in source order: its selector, the
// specificity, the media queries around it and its declarations.
const RULES = []
{
  let order = 0
  const flatten = (nodes, media) => {
    for (const n of nodes) {
      if (n.type === 'atrule') { if (n.name === 'media') flatten(n.nodes, [...media, n.params]); continue }
      if (n.type !== 'rule') continue
      const decls = n.nodes.filter((d) => d.type === 'decl').map((d) => ({ prop: d.prop, value: d.value, important: !!d.important, order: ++order }))
      // a rule for a pseudo-element (`x::after`) is kept apart: it styles that box, not `x`
      for (const sel of n.selectors) {
        const [base, pseudo = null] = sel.split('::')
        RULES.push({ sel: base, pseudo: pseudo && '::' + pseudo, sp: specificity(base), media, decls })
      }
    }
  }
  for (const sh of SHEETS) flatten(sh.nodes, [])
}

/**
 * The cascaded (specified) value of `prop` on `el` at viewport `width`, or null.
 * Inline styles (`style=""`, which the orb writes when a panel is dragged) beat every
 * normal rule and lose to an !important one. `states` lists user-action pseudo-classes
 * (e.g. ':focus-visible') to treat as matching; `pointer` is 'fine' or 'coarse'; `pseudo`
 * ('::after') reads that pseudo-element's box instead of the element's own.
 */
function cascaded(el, prop, width, { states = [], pointer = 'fine', pseudo = null, height = 1000 } = {}) {
  let best = null
  const cmp = (x, y) => { for (let i = 0; i < x.length; i++) if (x[i] !== y[i]) return x[i] - y[i]; return 0 }
  const offer = (key, value) => { if (!best || cmp(key, best.key) > 0) best = { key, value } }
  for (const r of RULES) {
    if (r.pseudo !== pseudo) continue
    if (!r.media.every((m) => mediaMatches(m, width, pointer, height))) continue
    let hit = false
    for (const d of r.decls) if (declValue(d, prop) !== undefined) { hit = true; break }
    if (!hit) continue
    let sel = r.sel
    for (const st of states) sel = sel.split(st).join('')
    let ok = false
    try { ok = el.matches(sel) } catch { ok = false }
    if (!ok) continue
    for (const d of r.decls) {
      const v = declValue(d, prop); if (v === undefined) continue
      offer([d.important ? 1 : 0, 0, ...r.sp, d.order], v)
    }
  }
  const inline = !pseudo && el.getAttribute('style')
  if (inline) {
    postcss.parse(`x{${inline}}`).walkDecls((d) => {
      const v = declValue(d, prop); if (v !== undefined) offer([d.important ? 1 : 0, 1, 0, 0, 0, 0], v)
    })
  }
  return best ? best.value : null
}
const at = (width, opts) => (sel, prop) => cascaded(document.querySelector(sel), prop, width, opts)
const px = (v) => (v && /^[\d.]+px$/.test(v) ? parseFloat(v) : NaN)
const em = (v) => (v && /^[\d.]+em$/.test(v) ? parseFloat(v) : NaN)
const shownEl = (el, width, opts) => {
  for (; el && el !== document.documentElement; el = el.parentElement) {
    if (cascaded(el, 'display', width, opts) === 'none') return false
  }
  return true
}
const shown = (sel, width, opts) => shownEl(document.querySelector(sel), width, opts)
// split a track list / shorthand at top-level spaces: "minmax(0, 1fr) auto" -> 2 parts
const parts = (v) => { const out = []; let depth = 0, cur = ''
  for (const ch of v || '') { if (ch === '(') depth++; if (ch === ')') depth--; if (ch === ' ' && !depth) { if (cur) out.push(cur); cur = '' } else cur += ch }
  if (cur) out.push(cur); return out }

// the page is parsed once; a test only toggles the ambient-mode class
beforeAll(() => {
  document.documentElement.innerHTML = HTML.replace(/^<!DOCTYPE html>\s*<html[^>]*>/i, '').replace(/<\/html>\s*$/i, '')
})
beforeEach(() => document.body.classList.remove('ambient-on'))

describe('#5071 the "ambient" control', () => {
  it('is a real button, so a keyboard reaches it at every width, and names its key', () => {
    const b = document.getElementById('ambientBtn')
    expect(b.tagName).toBe('BUTTON')
    expect(b.getAttribute('type')).toBe('button')
    expect(b.tabIndex).toBe(0)
    expect(b.textContent).toMatch(/ambient/i)
    expect(b.getAttribute('aria-keyshortcuts')).toBe('M')
    expect(document.querySelectorAll('#ambientBtn').length).toBe(1)
  })

  it('has a spoken name of its own; the key hint is not read into it', () => {
    const b = document.getElementById('ambientBtn')
    // aria-label wins over the contents, so the name is not the run-together "ambientM"
    expect(b.getAttribute('aria-label')).toBe('Ambient mode')
    const hint = b.querySelector('.k')
    expect(hint.textContent).toBe('M')
    expect(hint.getAttribute('aria-hidden')).toBe('true')
    // the name contains the words a sighted user reads on it (speech control: "click ambient")
    const visible = [...b.childNodes].filter((n) => !(n.nodeType === 1 && n.getAttribute('aria-hidden') === 'true')).map((n) => n.textContent).join('').trim()
    expect(visible).toBe('ambient')
    expect(b.getAttribute('aria-label').toLowerCase()).toContain(visible)
  })

  it.each([[390], [760]])('is shown at %s px and is a 44 px touch target with its own visible edge', (w) => {
    const css = at(w)
    expect(shown('#ambientBtn', w)).toBe(true)
    expect(px(css('#ambientBtn', 'min-height'))).toBeGreaterThanOrEqual(44)
    expect(px(css('#ambientBtn', 'min-width'))).toBeGreaterThanOrEqual(44)
    expect(css('#ambientBtn', 'display')).toBe('flex')   // what makes the two lines below centre the label
    expect(css('#ambientBtn', 'align-items')).toBe('center')
    expect(css('#ambientBtn', 'justify-content')).toBe('center')
    expect(css('#ambientBtn', 'border')).not.toMatch(/^(0|none)$/)
    expect(css('#ambientBtn', 'background')).not.toBe('none')
  })

  it.each([[390], [760]])('at %s px the rest of the key legend, and its close ✕, are hidden; no empty panel around the button', (w) => {
    const ctl = document.getElementById('controls')
    const x = document.createElement('span'); x.className = 'tile-x'; ctl.appendChild(x)   // orb.js injects this ✕
    try {
      for (const el of ctl.children) if (el.id !== 'ambientBtn') expect(shownEl(el, w), el.outerHTML).toBe(false)
      const css = at(w)
      expect(css('#controls', 'padding')).toBe('0')
      expect(css('#controls', 'border')).toBe('0')
      expect(css('#controls', 'background')).toBe('none')
      expect(css('#controls', 'backdrop-filter')).toBe('none')
      expect(css('#controls', '-webkit-backdrop-filter')).toBe('none')   // Safari
      expect(css('#controls', 'opacity')).toBe('1')
    } finally { x.remove() }
  })

  it.each([[390], [760]])('at %s px it stays in the bottom-right corner even after the legend was dragged and closed on a wide screen', (w) => {
    const ctl = document.getElementById('controls')
    // what orb.js restorePanels() and the dock's ✕ leave on the element
    ctl.setAttribute('style', 'left: 40px; top: 120px; right: auto; bottom: auto; transform: none; cursor: move')
    ctl.classList.add('tile-hidden')
    try {
      expect(shown('#ambientBtn', w)).toBe(true)
      const css = at(w)
      expect(css('#controls', 'right')).toBe('16px')
      expect(css('#controls', 'bottom')).toBe('16px')
      expect(css('#controls', 'left')).toBe('auto')
      expect(css('#controls', 'top')).toBe('auto')
      expect(css('#controls', 'transform')).toBe('none')
      // on a wide screen the closed legend stays closed, and a dragged one where it was put
      expect(shown('#ambientBtn', 1440)).toBe(false)
      ctl.classList.remove('tile-hidden')
      expect(at(1440)('#controls', 'left')).toBe('40px')
    } finally { ctl.removeAttribute('style'); ctl.classList.remove('tile-hidden') }
  })

  it('at 761 px and 1440 px it is a row of the legend again, and the other rows are back', () => {
    for (const w of [761, 1440]) {
      expect(shown('#ambientBtn', w)).toBe(true)
      expect(shown('#controls > div:nth-child(1)', w)).toBe(true)
      expect(at(w)('#ambientBtn', 'min-height')).toBe(null)
    }
  })

  it.each([
    ['display', 'block'], ['width', '100%'], ['margin', '0'], ['padding', '0'], ['border', '0'], ['background', 'none'],
    ['color', 'inherit'], ['font', 'inherit'], ['letter-spacing', 'inherit'], ['text-align', 'inherit'], ['cursor', 'pointer'],
  ])('on a wide screen it is drawn like the legend rows around it: %s %s', (prop, value) => {
    expect(at(1440)('#ambientBtn', prop)).toBe(value)
  })

  it('keyboard focus is visible at every width, and the phone pill keeps its shape when focused', () => {
    const focus = (w) => at(w, { states: [':focus-visible'] })
    for (const w of [390, 1440]) {
      expect(focus(w)('#ambientBtn', 'outline')).toMatch(/^1px solid /)
      expect(focus(w)('#ambientBtn', 'outline-offset')).toBe('2px')
    }
    expect(focus(1440)('#ambientBtn', 'border-radius')).toBe('4px')
    expect(focus(390)('#ambientBtn', 'border-radius')).toBe(at(390)('#ambientBtn', 'border-radius'))
    expect(at(390)('#ambientBtn', 'border-radius')).toBe('var(--r-pill)')
  })

  it.each([[761], [1024]])('on a touch screen at %s px (legend shown) its row is still a 44 px tap target, without moving anything', (w) => {
    const touch = at(w, { pointer: 'coarse' })
    const hit = at(w, { pointer: 'coarse', pseudo: '::after' })
    expect(touch('#ambientBtn', 'position')).toBe('relative')
    expect(hit('#ambientBtn', 'content')).toBe('""')
    expect(hit('#ambientBtn', 'position')).toBe('absolute')     // out of flow: the legend's rows stay where they are
    expect(px(hit('#ambientBtn', 'height'))).toBeGreaterThanOrEqual(44)
    expect(hit('#ambientBtn', 'left')).toBe('0')
    expect(hit('#ambientBtn', 'right')).toBe('0')               // as wide as the row (97 px)
    expect(hit('#ambientBtn', 'top')).toBe('50%')
    expect(hit('#ambientBtn', 'transform')).toBe('translateY(-50%)')   // centred on the row
    // the row itself is drawn as before
    expect(touch('#ambientBtn', 'min-height')).toBe(null)
    expect(touch('#ambientBtn', 'display')).toBe('block')
  })

  it('with a mouse, and on a phone (where the button is 44 px already), there is no extra tap area', () => {
    for (const w of [761, 1440]) expect(at(w, { pseudo: '::after' })('#ambientBtn', 'content')).toBe(null)
    expect(at(390, { pointer: 'coarse', pseudo: '::after' })('#ambientBtn', 'content')).toBe(null)
    expect(at(1440)('#ambientBtn', 'position')).toBe(null)
  })

  it('on a touch phone the button reads "ambient" alone: the "M" names a key the phone has no keyboard for', () => {
    for (const w of [390, 760]) expect(shown('#ambientBtn .k', w, { pointer: 'coarse' }), `${w} px, touch`).toBe(false)
    // a narrow window with a mouse has the keyboard, and a touch screen wide enough for the
    // legend shows every row's key alike
    expect(shown('#ambientBtn .k', 390)).toBe(true)
    expect(shown('#ambientBtn .k', 1024, { pointer: 'coarse' })).toBe(true)
    expect(shown('#ambientBtn .k', 1440)).toBe(true)
  })

  it('goes away with every other control while ambient mode is on', () => {
    document.body.classList.add('ambient-on')
    expect(shown('#ambientBtn', 390)).toBe(false)
    expect(shown('#ambientBtn', 1440)).toBe(false)
  })
})

// parse grid-template-areas into { name: [[row, col], ...] }
function areaCells(tpl) {
  const rows = [...tpl.matchAll(/"([^"]*)"/g)].map((m) => m[1].trim().split(/\s+/))
  const cells = {}
  rows.forEach((r, y) => r.forEach((name, x) => { if (name !== '.') (cells[name] ||= []).push([y, x]) }))
  return { rows, cells }
}

describe.each([[390], [760]])('#5071 ambient mode at %s px: each panel in its own grid cell', (W) => {
  const PANELS = ['.am-id', '.am-clock', '.am-stats', '.am-mood', '.am-status', '.am-ribbon']
  beforeEach(() => document.body.classList.add('ambient-on'))

  it('the HUD is a grid, and every panel is an in-flow grid item in a cell of its own', () => {
    const css = at(W)
    expect(css('#ambientHud', 'display')).toBe('grid')
    const { cells } = areaCells(css('#ambientHud', 'grid-template-areas') || '')
    const used = new Set()
    for (const p of PANELS) {
      expect(['absolute', 'fixed'], `${p} is taken out of the grid`).not.toContain(css(p, 'position'))
      expect(css(p, 'transform') ?? 'none').toBe('none')
      // the wide layout's top/right/bottom/left would shift a relatively placed panel onto its neighbour
      for (const side of ['top', 'right', 'bottom', 'left']) expect(css(p, side), `${p} ${side}`).toBe('auto')
      const area = css(p, 'grid-area')
      expect(cells[area], `${p} has no cell`).toBeTruthy()
      for (const c of cells[area]) {
        expect(used.has(String(c)), `${p} shares a cell`).toBe(false)
        used.add(String(c))
      }
    }
  })

  it('rows grow with their content; only the empty middle row (the sphere\'s room) gives way', () => {
    const css = at(W)
    const { rows } = areaCells(css('#ambientHud', 'grid-template-areas') || '')
    const tracks = parts(css('#ambientHud', 'grid-template-rows'))
    expect(tracks.length).toBe(rows.length)
    rows.forEach((r, i) => expect(tracks[i], `row ${i}`).toBe(r.every((n) => n === '.') ? 'minmax(0, 1fr)' : 'auto'))
  })

  it('the name column can shrink to make room for the clock; the clock keeps its width', () => {
    const css = at(W)
    expect(parts(css('#ambientHud', 'grid-template-columns'))).toEqual(['minmax(0, 1fr)', 'auto'])
    expect(css('.am-id', 'min-width')).toBe('0')
    expect(css('.am-id', 'max-width')).toBe('none')
    expect(px(css('#ambientHud', 'column-gap')) || parseFloat(css('#ambientHud', 'column-gap'))).toBeGreaterThan(0)
    const pad = parts(css('#ambientHud', 'padding'))   // top, sides: text keeps off the frame's edges
    expect(parseFloat(pad[0])).toBeGreaterThan(0)
    expect(parseFloat(pad[1])).toBeGreaterThan(0)
  })

  it('caption above the status line, mood above the verb, each in its own row', () => {
    const css = at(W)
    const { cells } = areaCells(css('#ambientHud', 'grid-template-areas') || '')
    const row = (p) => Math.max(...cells[css(p, 'grid-area')].map(([y]) => y))
    const top = (p) => Math.min(...cells[css(p, 'grid-area')].map(([y]) => y))
    expect(row('.am-id')).toBeLessThan(top('.am-stats'))     // the caption lives in .am-id
    expect(row('.am-stats')).toBeLessThan(top('.am-mood'))
    expect(row('.am-mood')).toBeLessThan(top('.am-status'))
    expect(row('.am-status')).toBeLessThan(top('.am-ribbon'))
  })

  it('the status panel and the mood get the whole width, not a fraction of the screen', () => {
    const css = at(W)
    const { rows, cells } = areaCells(css('#ambientHud', 'grid-template-areas') || '')
    for (const p of ['.am-stats', '.am-mood', '.am-status', '.am-ribbon']) expect(cells[css(p, 'grid-area')].length, p).toBe(rows[0].length)
    expect(css('.am-mood', 'width')).toBe('auto')
    expect(css('.am-mood', 'max-width')).toBe('none')
    expect(css('.am-stats', 'width')).toBe('auto')
    expect(css('.am-stats', 'min-width')).toBe('0')
    expect(css('.am-stats', 'max-width')).toBe('none')
  })

  it('the ribbon leaves room under it for its "-30 min / now" labels (1.9em below the track)', () => {
    expect(em(parts(at(W)('.am-ribbon', 'margin'))[2])).toBeGreaterThanOrEqual(2.6)
  })

  it('the name is set tighter than on a wide screen, so a typical name fits', () => {
    expect(em(at(W)('#amAgent', 'letter-spacing'))).toBeLessThan(em(at(1440)('#amAgent', 'letter-spacing')))
  })
})

// A phone held sideways is 320–375 px tall, against about 400 px of text in the upright
// rows: the rows below the mood (verb, ribbon) were pushed past the bottom edge and cut off.
// Sideways, the status panel runs down the left and the mood and verb down the right.
describe.each([[667, 324], [568, 320], [740, 360], [640, 360], [667, 375]])('#5071 ambient mode on a %s × %s phone held sideways', (W, H) => {
  const PANELS = ['.am-id', '.am-clock', '.am-stats', '.am-mood', '.am-status', '.am-ribbon']
  const css = (sel, prop) => cascaded(document.querySelector(sel), prop, W, { height: H })
  beforeEach(() => document.body.classList.add('ambient-on'))
  const grid = () => areaCells(css('#ambientHud', 'grid-template-areas') || '')
  const cols = (p) => new Set(grid().cells[css(p, 'grid-area')].map(([, x]) => x))
  const rowsOf = (p) => grid().cells[css(p, 'grid-area')].map(([y]) => y)

  it('the HUD is a grid, and every panel is an in-flow grid item in a cell of its own', () => {
    expect(css('#ambientHud', 'display')).toBe('grid')
    const { cells } = grid()
    const used = new Set()
    for (const p of PANELS) {
      expect(['absolute', 'fixed']).not.toContain(css(p, 'position'))
      for (const side of ['top', 'right', 'bottom', 'left']) expect(css(p, side), `${p} ${side}`).toBe('auto')
      expect(cells[css(p, 'grid-area')], `${p} has no cell`).toBeTruthy()
      for (const c of cells[css(p, 'grid-area')]) { expect(used.has(String(c)), `${p} shares a cell`).toBe(false); used.add(String(c)) }
    }
  })

  it('the status panel has a column to itself; the mood and the verb share the other, mood above verb', () => {
    for (const p of ['.am-mood', '.am-status']) for (const x of cols(p)) expect(cols('.am-stats').has(x), p).toBe(false)
    expect([...cols('.am-mood')]).toEqual([...cols('.am-status')])
    expect(Math.max(...rowsOf('.am-mood'))).toBeLessThan(Math.min(...rowsOf('.am-status')))
    // the status panel spans the rows the mood and the verb stack in, instead of adding its own
    expect(Math.min(...rowsOf('.am-stats'))).toBeLessThanOrEqual(Math.min(...rowsOf('.am-mood')))
    expect(Math.max(...rowsOf('.am-stats'))).toBeGreaterThanOrEqual(Math.max(...rowsOf('.am-status')))
  })

  it('the name, the panels and the ribbon stack top to bottom; the ribbon is the last row, full width', () => {
    const { rows } = grid()
    expect(Math.max(...rowsOf('.am-id'))).toBeLessThan(Math.min(...rowsOf('.am-stats')))
    expect(Math.max(...rowsOf('.am-clock'))).toBeLessThan(Math.min(...rowsOf('.am-mood')))
    expect(rowsOf('.am-ribbon').every((y) => y === rows.length - 1)).toBe(true)
    expect(cols('.am-ribbon').size).toBe(rows[0].length)
  })

  it('only the gap between the mood and the verb gives way; every other row is as tall as its content', () => {
    const { rows } = grid()
    const tracks = parts(css('#ambientHud', 'grid-template-rows'))
    expect(tracks.length).toBe(rows.length)
    const room = rows.findIndex((r) => [...cols('.am-mood')].every((x) => r[x] === '.'))
    expect(room).toBeGreaterThan(Math.max(...rowsOf('.am-mood')))
    expect(room).toBeLessThan(Math.min(...rowsOf('.am-status')))
    tracks.forEach((t, i) => expect(t, `row ${i}`).toBe(i === room ? 'minmax(0, 1fr)' : 'auto'))
  })

  it('the mood keeps a gap under the clock\'s date instead of starting on the next line', () => {
    expect(em(css('.am-mood', 'margin-top'))).toBeGreaterThan(0)
  })

  it('the verb sits at the foot of its column, under the mood, aligned with it', () => {
    expect(css('.am-status', 'align-self')).toBe('end')
    expect(css('.am-status', 'text-align')).toBe(css('.am-mood', 'text-align'))
  })
})

// Most phones held sideways are wider than 760 px (844 × 390, 852 × 393, 896 × 414,
// 915 × 412, 932 × 430), so they get the wide layout, where the name block and the clock
// are 4.4em tall from 3.2vmin (measured in Chromium: the 2.5em title, its .36em margin and
// the caption) and the status panel and "notes used" start at 14vmin. Under about 407 px
// of height 14vmin is above the end of those blocks, and the caption was drawn over the
// panel's numbers (97 px² at 844 × 390) and the date over "notes used" (126 px²).
// `len` turns a value of vmin and em terms (or a calc() of them) into px at that size.
const len = (v, H, W) => {
  const vmin = Math.min(W, H) / 100, em = 10   // #ambientHud's font-size is clamp(10px, 1.05vmin, 22px): 10px under 952 px
  const terms = String(v).replace(/^calc\((.*)\)$/, '$1').split('+').map((t) => t.trim())
  return terms.reduce((sum, t) => {
    const m = t.match(/^([\d.]+)(vmin|em|px)$/)
    if (!m) throw new Error(`length this spec does not model: ${v}`)
    return sum + +m[1] * { vmin, em, px: 1 }[m[2]]
  }, 0)
}
describe.each([[844, 390], [852, 393], [896, 414], [915, 412], [932, 430]])('#5071 a %s × %s phone held sideways gets the wide layout', (W, H) => {
  beforeEach(() => document.body.classList.add('ambient-on'))
  const css = (sel, prop) => cascaded(document.querySelector(sel), prop, W, { height: H, pointer: 'coarse' })
  it('the status panel and "notes used" start a line below the name and the clock, not on them', () => {
    expect(css('#ambientHud', 'display')).toBe('block')
    const blockEnd = len(css('.am-id', 'top'), H, W) + 4.4 * 10
    expect(len(css('.am-clock', 'top'), H, W)).toBe(len(css('.am-id', 'top'), H, W))
    for (const p of ['.am-stats', '.am-used']) expect(len(css(p, 'top'), H, W), p).toBeGreaterThanOrEqual(blockEnd + 8)
  })
})

describe('#5071 a phone held upright keeps the one-column rows', () => {
  beforeEach(() => document.body.classList.add('ambient-on'))
  it.each([[390, 844], [390, 600], [360, 640], [760, 844]])('%s × %s', (W, H) => {
    const css = (sel, prop) => cascaded(document.querySelector(sel), prop, W, { height: H })
    expect(parts(css('#ambientHud', 'grid-template-columns'))).toEqual(['minmax(0, 1fr)', 'auto'])
    expect(css('#ambientHud', 'grid-template-areas')).toBe(at(390)('#ambientHud', 'grid-template-areas'))
    expect(css('.am-status', 'text-align')).toBe('center')
  })
})

// On a phone the button sits in the bottom-right corner and a note's panel in the right
// gutter above it (its top floored at 224 px under the state box, styles.css). On a short
// screen a long note reaches the corner, so while a note is open the button gives way and
// the panel keeps the height it always had; closing the note brings the button back.
describe('#5071 on a phone the ambient button gives way while a note is open', () => {
  const insp = () => document.getElementById('inspector')
  afterEach(() => insp().classList.remove('show'))
  it.each([[390], [568], [760]])('at %s px: hidden while the note panel is shown, back once it closes', (w) => {
    expect(shown('#ambientBtn', w)).toBe(true)
    insp().classList.add('show')
    expect(shown('#ambientBtn', w)).toBe(false)
    expect(shown('#ambientBtn', w, { pointer: 'coarse' })).toBe(false)
    expect(shown('#ambientBtn', w, { height: 320 })).toBe(false)   // held sideways too
    insp().classList.remove('show')
    expect(shown('#ambientBtn', w)).toBe(true)
  })
  it('a closed legend stays closed and a dragged one is not moved: only display changes', () => {
    insp().classList.add('show')
    expect(at(390)('#controls', 'right')).toBe('16px')
    expect(at(390)('#controls', 'bottom')).toBe('16px')
  })
  it('on a wide screen the legend row stays while a note is open', () => {
    insp().classList.add('show')
    for (const w of [761, 1440]) expect(shown('#ambientBtn', w)).toBe(true)
  })
  it('the note panel keeps its own height cap at every width: no phone-only cut', () => {
    for (const w of [360, 390, 568, 667, 740, 760, 1440]) expect(at(w)('#inspector', 'max-height'), `${w} px`).toBe('min(82vh, calc(100vh - 224px - 26px))')
  })
})

describe('#5071 a name too long for its panel ends in an ellipsis at every width', () => {
  beforeEach(() => document.body.classList.add('ambient-on'))
  it.each([[390], [760], [761], [1440]])('%s px', (w) => {
    const css = at(w)
    expect(css('#amAgent', 'overflow')).toBe('hidden')
    expect(css('#amAgent', 'text-overflow')).toBe('ellipsis')
    expect(css('#amAgent', 'white-space')).toBe('nowrap')
  })
})

describe.each([[761], [1440]])('#5071 ambient mode at %s px is the wide layout, unchanged', (W) => {
  beforeEach(() => document.body.classList.add('ambient-on'))
  it.each([
    ['#ambientHud', 'display', 'block'],
    ['.am-id', 'position', 'absolute'],
    ['.am-id', 'max-width', '60vw'],
    ['.am-stats', 'top', '14vmin'],
    ['.am-used', 'top', '14vmin'],
    ['.am-mood', 'bottom', '9vmin'],
    ['.am-mood', 'width', '24vw'],
    ['.am-status', 'left', '26vw'],
    ['.am-status', 'bottom', '8.4vmin'],
    ['.am-ribbon', 'bottom', '3.6vmin'],
    ['#amAgent', 'letter-spacing', '.3em'],
  ])('%s %s stays %s', (sel, prop, value) => {
    expect(at(W)(sel, prop)).toBe(value)
  })
})

describe('#5071 the orb\'s title is not a fixed agent\'s name', () => {
  afterEach(() => { document.getElementById('orbName').textContent = 'BRAIN ORB'; document.title = 'Brain Orb — The Self-Rendering Mind' })
  it('the page ships a neutral title', () => {
    expect(document.title).toBe('Brain Orb — The Self-Rendering Mind')
    const h1 = document.querySelector('#title h1')
    expect(h1.querySelector('#orbName').textContent).toBe('BRAIN ORB')
    expect(document.querySelectorAll('#title h1').length).toBe(1)
    expect(document.title + h1.textContent).not.toMatch(/cornelius/i)
  })
  it('once the host names the agent, the on-page title carries its name', () => {
    showAgentName(document, 'research-bot')
    expect(document.querySelector('#title h1').textContent).toBe('◇ RESEARCH-BOT')
    // the orb runs in a frame on the agent page: a frame's document title never reaches the
    // browser tab, so it is left alone
    expect(document.title).toBe('Brain Orb — The Self-Rendering Mind')
  })
})
