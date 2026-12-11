/**
 * BRANDING-001 — the token layer and the DOM helpers the branding store uses.
 *
 * The load-bearing claim: with no accent configured, every action-primary
 * utility computes to the stock indigo value. Each token is
 * rgb(var(--brand-action-primary-N, <stock channels>) / <alpha-value>), so this
 * spec resolves the real tailwind config and checks every fallback against
 * tailwindcss/colors.
 */
import { describe, expect, it } from 'vitest'
import { createRequire } from 'node:module'
import colors from 'tailwindcss/colors.js'
import {
  ACCENT_STEPS, accentVar, applyAccentScale, applyFavicon, isBrandAssetUrl,
  ANCHOR_ATTR, ANCHOR_VARS, applyAnchor, anchorPreview,
} from '@/utils/brandTheme'
import { getBrandName, onBrandNameChange, setBrandName, STOCK_BRAND_NAME } from '@/utils/brandName'

const require = createRequire(import.meta.url)
const loadConfig = require('tailwindcss/loadConfig')
const config = loadConfig(require.resolve('../../tailwind.config.js'))
const tokens = config.theme.extend.colors

const channels = (hex) => [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16)).join(' ')

function fakeRoot() {
  const props = new Map()
  return {
    props,
    style: {
      setProperty: (k, v) => props.set(k, v),
      removeProperty: (k) => props.delete(k),
    },
  }
}

describe('action-primary token layer', () => {
  it('has every stock step', () => {
    expect(Object.keys(tokens['action-primary'])).toEqual(Object.keys(colors.indigo))
    expect(ACCENT_STEPS).toEqual(Object.keys(colors.indigo))
  })

  it('falls back to the exact stock indigo channels, so unset = unchanged', () => {
    for (const [step, hex] of Object.entries(colors.indigo)) {
      expect(tokens['action-primary'][step]).toBe(
        'rgb(var(' + accentVar(step) + ', ' + channels(hex) + ') / <alpha-value>)',
      )
    }
  })

  it('leaves every other family a plain palette alias', () => {
    expect(tokens['status-success']).toBe(colors.green)
    expect(tokens['status-danger']).toBe(colors.red)
    expect(tokens['accent-purple']).toBe(colors.purple)
  })
})

describe('applyAccentScale', () => {
  const scale = Object.fromEntries(ACCENT_STEPS.map((s, i) => [s, i + ' 0 0']))

  it('sets one variable per step', () => {
    const root = fakeRoot()
    applyAccentScale(root, scale)
    expect(root.props.get(accentVar('600'))).toBe('6 0 0')
    expect(root.props.size).toBe(ACCENT_STEPS.length)
  })

  it('removes them all for the stock accent', () => {
    const root = fakeRoot()
    applyAccentScale(root, scale)
    applyAccentScale(root, null)
    expect(root.props.size).toBe(0)
  })

  it('skips a malformed step rather than writing CSS it was not given', () => {
    const root = fakeRoot()
    applyAccentScale(root, { ...scale, 600: 'red; background: url(x)' })
    expect(root.props.has(accentVar('600'))).toBe(false)
    expect(root.props.get(accentVar('500'))).toBe('5 0 0')
  })
})

describe('isBrandAssetUrl', () => {
  it('accepts only same-origin branding asset paths', () => {
    expect(isBrandAssetUrl('/api/branding/assets/logo_light?v=abc')).toBe(true)
    expect(isBrandAssetUrl('https://evil.example/x.svg')).toBe(false)
    expect(isBrandAssetUrl('//evil.example/api/branding/assets/x')).toBe(false)
    expect(isBrandAssetUrl('javascript:alert(1)')).toBe(false)
    expect(isBrandAssetUrl(null)).toBe(false)
  })
})

describe('brand name', () => {
  it('defaults to Trinity and notifies on change', () => {
    const seen = []
    const off = onBrandNameChange((n) => seen.push(n))
    setBrandName('Acme')
    expect(getBrandName()).toBe('Acme')
    setBrandName('   ')
    expect(getBrandName()).toBe(STOCK_BRAND_NAME)
    off()
    setBrandName('Other')
    expect(seen).toEqual(['Acme', 'Trinity'])
    setBrandName('')
  })
})

// --------------------------------------------------------------------------
// The anchor colour: one ground (top bar, sign-in background, department
// headers) and the ink on it. Unset must leave the page exactly stock.
// --------------------------------------------------------------------------

function fakeRootWithAttrs() {
  const root = fakeRoot()
  root.attrs = new Map()
  root.setAttribute = (k, v) => root.attrs.set(k, String(v))
  root.removeAttribute = (k) => root.attrs.delete(k)
  return root
}
const NAVY = { bg: '0 36 73', ink: '255 255 255', ink_muted: '179 189 200', contrast: 15.92, ink_is_light: true }

describe('anchor token layer', () => {
  it('reads only the anchor variables, with a stock surface fallback', () => {
    expect(tokens.anchor).toEqual({
      DEFAULT: 'rgb(var(' + ANCHOR_VARS.bg + ', 255 255 255) / <alpha-value>)',
      ink: 'rgb(var(' + ANCHOR_VARS.ink + ', ' + channels(colors.gray[900]) + ') / <alpha-value>)',
      'ink-muted': 'rgb(var(' + ANCHOR_VARS.ink_muted + ', ' + channels(colors.gray[600]) + ') / <alpha-value>)',
    })
  })
})

describe('applyAnchor', () => {
  it('sets the three variables and marks the root', () => {
    const root = fakeRootWithAttrs()
    applyAnchor(root, NAVY)
    expect(root.props.get(ANCHOR_VARS.bg)).toBe('0 36 73')
    expect(root.props.get(ANCHOR_VARS.ink)).toBe('255 255 255')
    expect(root.props.get(ANCHOR_VARS.ink_muted)).toBe('179 189 200')
    expect(root.attrs.has(ANCHOR_ATTR)).toBe(true)
  })

  it('no anchor leaves no variable and no marker: the stock CSS applies untouched', () => {
    const root = fakeRootWithAttrs()
    applyAnchor(root, NAVY)
    applyAnchor(root, null)
    expect(root.props.size).toBe(0)
    expect(root.attrs.size).toBe(0)
  })

  it('refuses a malformed anchor whole rather than half-applying it', () => {
    const root = fakeRootWithAttrs()
    applyAnchor(root, { ...NAVY, ink: 'red; background: url(x)' })
    expect(root.props.size).toBe(0)
    expect(root.attrs.size).toBe(0)
  })
})

describe('anchorPreview (the Settings form, before saving)', () => {
  const lum = (ch) => {
    const [r, g, b] = ch.split(' ').map((c) => {
      const v = Number(c) / 255
      return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4
    })
    return 0.2126 * r + 0.7152 * g + 0.0722 * b
  }
  const ratio = (a, b) => (Math.max(lum(a), lum(b)) + 0.05) / (Math.min(lum(a), lum(b)) + 0.05)

  it.each([
    ['#002449', '255 255 255'],
    ['#ffd100', '17 24 39'],
    ['#777777', '0 0 0'],
    ['#009ddb', '17 24 39'],
  ])('picks the same ink as the server for %s', (hex, ink) => {
    expect(anchorPreview(hex).ink).toBe(ink)
  })

  it('every ink it picks meets AA (4.5:1) on the anchor', () => {
    for (let r = 0; r < 256; r += 0x33) for (let g = 0; g < 256; g += 0x33) for (let b = 0; b < 256; b += 0x33) {
      const hex = '#' + [r, g, b].map((v) => v.toString(16).padStart(2, '0')).join('')
      const p = anchorPreview(hex)
      expect(ratio(p.ink, p.bg)).toBeGreaterThanOrEqual(4.5)
      expect(p.contrast).toBeGreaterThanOrEqual(4.5)
    }
  })

  it('is null for anything but #rrggbb', () => {
    expect(anchorPreview('#fff')).toBe(null)
    expect(anchorPreview('navy')).toBe(null)
    expect(anchorPreview(null)).toBe(null)
  })
})
