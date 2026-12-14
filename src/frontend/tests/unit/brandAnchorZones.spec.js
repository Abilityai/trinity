import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { ANCHOR_ATTR, ANCHOR_VARS } from '@/utils/brandTheme'

/**
 * @source-text-pin: FleetGrid has no mountable harness in unit tests (it needs
 * the grid store, layout and pointer capture), and what this pins is scoped
 * CSS keyed on a root attribute, which jsdom does not cascade from an SFC
 * <style scoped> block. The store/theme specs prove the attribute and the
 * variables are set only when an anchor is configured.
 *
 * BRANDING-001 — the Dashboard's department headers take the anchor colour
 * only under :root[data-brand-anchor]; the stock header rule is untouched.
 */
const src = readFileSync(fileURLToPath(new URL('../../src/components/FleetGrid.vue', import.meta.url)), 'utf8')
const css = src.slice(src.indexOf('<style scoped>'))
const rule = (selector) => {
  const at = css.indexOf(selector + ' {')
  return at < 0 ? null : css.slice(at, css.indexOf('}', at) + 1)
}

describe('department headers and the anchor colour', () => {
  it('the stock header rule is unchanged: the department colour, no fill', () => {
    const stock = rule('.gv-zonehead')
    expect(stock).toContain('color: var(--zc);')
    expect(stock).not.toMatch(/background/)
    expect(stock).not.toMatch(/brand-anchor/)
  })

  it('only the anchored rule fills the header with the anchor and its ink', () => {
    const anchored = rule(`:root[${ANCHOR_ATTR}] .gv-zonehead`)
    expect(anchored).not.toBe(null)
    expect(anchored).toContain(`background: rgb(var(${ANCHOR_VARS.bg}));`)
    expect(anchored).toContain(`color: rgb(var(${ANCHOR_VARS.ink}));`)
    expect(rule(`:root[${ANCHOR_ATTR}] .gv-zonehead .zstat`)).toContain(`color: rgb(var(${ANCHOR_VARS.ink_muted}));`)
  })

  it('keeps the department colour as a swatch, so identity is not lost on the fill', () => {
    expect(rule(`:root[${ANCHOR_ATTR}] .gv-zonehead::before`)).toContain('background: var(--zc);')
  })

  it('no other rule reads the anchor variables', () => {
    const uses = css.split('\n').filter((l) => l.includes('--brand-anchor'))
    const anchoredBlocks = css.split(`:root[${ANCHOR_ATTR}]`).slice(1).map((b) => b.slice(0, b.indexOf('}')))
    for (const line of uses) expect(anchoredBlocks.some((b) => b.includes(line.trim()))).toBe(true)
  })
})
