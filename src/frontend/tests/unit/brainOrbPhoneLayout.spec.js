// @vitest-environment jsdom
/**
 * Abilityai/trinity#5071 — the Brain Orb's ambient (watch-only) view at phone width.
 *
 * The orb is a static page under public/brain-orb/ (index.html + styles.css +
 * orb-trinity.css). vitest cannot run it (WebGL at module top level) and jsdom does
 * no layout, so this spec loads the REAL markup and the REAL two stylesheets and
 * resolves the cascade itself — media queries by viewport width, selector matching
 * by the DOM (`Element.matches`), specificity, !important, source order — to read
 * the value each property takes at a given width. What it asserts is what a person
 * on a phone meets:
 *   - the "ambient" control is a real button, and at 390 px it is shown and at least
 *     44 × 44 px (it sat inside #controls, which is display:none under 760 px);
 *   - in ambient mode at 390 px every panel is a grid item in its own cell, so the
 *     caption, the status line, the agent name, the verb and the mood can no longer
 *     be placed over one another, and the agent name ends in an ellipsis instead of
 *     a hard cut;
 *   - at 1440 px nothing of the wide layout changed.
 * The glyph-box measurements in a real browser are in the PR; this spec is the
 * regression guard that runs on every unit run.
 */
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { beforeAll, beforeEach, describe, expect, it } from 'vitest'
import postcss from 'postcss'
import selectorParser from 'postcss-selector-parser'

const ORB = resolve(__dirname, '../../public/brain-orb')
const HTML = readFileSync(`${ORB}/index.html`, 'utf8')
// the order index.html links them in
const SHEETS = ['styles.css', 'orb-trinity.css'].map((f) => postcss.parse(readFileSync(`${ORB}/${f}`, 'utf8')))

function mediaMatches(params, width) {
  return params.split(/\band\b/).map((s) => s.trim()).filter(Boolean).every((p) => {
    let m = p.match(/^\(\s*max-width\s*:\s*([\d.]+)px\s*\)$/)
    if (m) return width <= +m[1]
    m = p.match(/^\(\s*min-width\s*:\s*([\d.]+)px\s*\)$/)
    if (m) return width >= +m[1]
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
      else if (n.type === 'pseudo') { if (!/^:(not|is)$/.test(n.value)) b++ }   // :not()/:is() count their argument, walked below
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
      for (const sel of n.selectors) if (!sel.includes('::')) RULES.push({ sel, sp: specificity(sel), media, decls })
    }
  }
  for (const sh of SHEETS) flatten(sh.nodes, [])
}

/** The cascaded (specified) value of `prop` on `el` at viewport `width`, or null. */
function cascaded(el, prop, width) {
  let best = null
  const cmp = (x, y) => { for (let i = 0; i < x.length; i++) if (x[i] !== y[i]) return x[i] - y[i]; return 0 }
  for (const r of RULES) {
    if (!r.media.every((m) => mediaMatches(m, width))) continue
    let hit = false
    for (const d of r.decls) if (declValue(d, prop) !== undefined) { hit = true; break }
    if (!hit) continue
    let ok = false
    try { ok = el.matches(r.sel) } catch { ok = false }
    if (!ok) continue
    for (const d of r.decls) {
      const v = declValue(d, prop); if (v === undefined) continue
      const key = [d.important ? 1 : 0, ...r.sp, d.order]
      if (!best || cmp(key, best.key) > 0) best = { key, value: v }
    }
  }
  return best ? best.value : null
}
const at = (width) => (sel, prop) => cascaded(document.querySelector(sel), prop, width)
const px = (v) => (v && /^[\d.]+px$/.test(v) ? parseFloat(v) : NaN)
const shown = (sel, width) => {
  for (let el = document.querySelector(sel); el && el !== document.documentElement; el = el.parentElement) {
    if (cascaded(el, 'display', width) === 'none') return false
  }
  return true
}

// the page is parsed once; a test only toggles the ambient-mode class
beforeAll(() => {
  document.documentElement.innerHTML = HTML.replace(/^<!DOCTYPE html>\s*<html[^>]*>/i, '').replace(/<\/html>\s*$/i, '')
})
beforeEach(() => document.body.classList.remove('ambient-on'))

describe('#5071 the "ambient" control', () => {
  it('is a real button, so a keyboard reaches it at every width', () => {
    const b = document.getElementById('ambientBtn')
    expect(b.tagName).toBe('BUTTON')
    expect(b.getAttribute('type')).toBe('button')
    expect(b.tabIndex).toBe(0)
    expect(b.textContent).toMatch(/ambient/i)
  })

  it('is shown at 390 px and is a 44 px touch target', () => {
    const css = at(390)
    expect(shown('#ambientBtn', 390)).toBe(true)
    expect(px(css('#ambientBtn', 'min-height'))).toBeGreaterThanOrEqual(44)
    expect(px(css('#ambientBtn', 'min-width'))).toBeGreaterThanOrEqual(44)
  })

  it('is still shown at 1440 px, and the rest of the key legend with it', () => {
    expect(shown('#ambientBtn', 1440)).toBe(true)
    expect(shown('#controls > div:nth-child(1)', 1440)).toBe(true)
  })

  it('goes away with every other control while ambient mode is on', () => {
    document.body.classList.add('ambient-on')
    expect(shown('#ambientBtn', 390)).toBe(false)
    expect(shown('#ambientBtn', 1440)).toBe(false)
  })
})

// parse grid-template-areas into { name: Set("row,col") }
function areaCells(tpl) {
  const rows = [...tpl.matchAll(/"([^"]*)"/g)].map((m) => m[1].trim().split(/\s+/))
  const cells = {}
  rows.forEach((r, y) => r.forEach((name, x) => { if (name !== '.') (cells[name] ||= []).push([y, x]) }))
  return { rows, cells }
}

describe('#5071 ambient mode at 390 px: nothing can print over anything else', () => {
  const PANELS = ['.am-id', '.am-clock', '.am-stats', '.am-mood', '.am-status', '.am-ribbon']
  beforeEach(() => document.body.classList.add('ambient-on'))

  it('the HUD is a grid, and every panel is a grid item in a named cell', () => {
    const css = at(390)
    expect(css('#ambientHud', 'display')).toBe('grid')
    const { cells } = areaCells(css('#ambientHud', 'grid-template-areas') || '')
    const used = new Set()
    for (const p of PANELS) {
      expect(['absolute', 'fixed'], `${p} is taken out of the grid`).not.toContain(css(p, 'position'))
      expect(css(p, 'transform') ?? 'none').toBe('none')
      const area = css(p, 'grid-area')
      expect(cells[area], `${p} has no cell`).toBeTruthy()
      for (const c of cells[area]) {
        expect(used.has(String(c)), `${p} shares a cell`).toBe(false)
        used.add(String(c))
      }
    }
  })

  it('caption above the status line, mood above the verb, each in its own row', () => {
    const css = at(390)
    const { cells } = areaCells(css('#ambientHud', 'grid-template-areas') || '')
    const row = (p) => Math.max(...cells[css(p, 'grid-area')].map(([y]) => y))
    const top = (p) => Math.min(...cells[css(p, 'grid-area')].map(([y]) => y))
    expect(row('.am-id')).toBeLessThan(top('.am-stats'))     // the caption lives in .am-id
    expect(row('.am-stats')).toBeLessThan(top('.am-mood'))
    expect(row('.am-mood')).toBeLessThan(top('.am-status'))
    expect(row('.am-status')).toBeLessThan(top('.am-ribbon'))
  })

  it('the mood gets the whole width, not a quarter of it', () => {
    const css = at(390)
    const { rows, cells } = areaCells(css('#ambientHud', 'grid-template-areas') || '')
    expect(cells[css('.am-mood', 'grid-area')].length).toBe(rows[0].length)
    expect(css('.am-mood', 'width')).not.toMatch(/vw$/)
  })

  it('a name too long for the row ends in an ellipsis, not a hard cut', () => {
    const css = at(390)
    expect(css('#amAgent', 'overflow')).toBe('hidden')
    expect(css('#amAgent', 'text-overflow')).toBe('ellipsis')
    expect(css('#amAgent', 'white-space')).toBe('nowrap')
  })
})

describe('#5071 ambient mode at 1440 px is unchanged', () => {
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
  ])('%s %s stays %s', (sel, prop, value) => {
    expect(at(1440)(sel, prop)).toBe(value)
  })
})
