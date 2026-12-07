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
