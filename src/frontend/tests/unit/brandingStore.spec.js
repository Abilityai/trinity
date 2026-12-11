// @vitest-environment jsdom
/**
 * BRANDING-001 — the branding store: one public read at start-up, applied to
 * the token variables, the favicon and the tab-title name; a failed read keeps
 * the stock branding (cosmetic, and the stock UI is the honest fallback).
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'

vi.hoisted(() => {
  const store = new Map()
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true,
    value: {
      getItem: (k) => (store.has(k) ? store.get(k) : null),
      setItem: (k, v) => store.set(k, String(v)),
      removeItem: (k) => store.delete(k),
      clear: () => store.clear(),
    },
  })
})
vi.mock('@/api', () => ({ default: { get: vi.fn(), put: vi.fn(), delete: vi.fn(), post: vi.fn() } }))

import api from '@/api'
import { useBrandingStore, BRANDING_CACHE_KEY } from '@/stores/branding'
import { getBrandName, setBrandName } from '@/utils/brandName'
import { accentVar, ANCHOR_ATTR, ANCHOR_VARS } from '@/utils/brandTheme'

const SCALE = { 50: '1 1 1', 100: '2 2 2', 200: '3 3 3', 300: '4 4 4', 400: '5 5 5', 500: '6 6 6',
  600: '7 7 7', 700: '8 8 8', 800: '9 9 9', 900: '10 10 10', 950: '11 11 11' }
const ACME = {
  product_name: 'Acme Agents', short_name: 'Acme', tagline: 'Agents at work', support_url: 'https://help.example.com',
  footer_text: '(c) Acme', accent_color: '#e4002b', accent_scale: SCALE, accent_closest_step: '600',
  logo_light_url: '/api/branding/assets/logo_light?v=1', logo_dark_url: '/api/branding/assets/logo_dark?v=1',
  favicon_url: null, customized: true,
}

beforeEach(() => {
  setActivePinia(createPinia())
  vi.clearAllMocks()
  localStorage.clear()
  setBrandName('')
  document.documentElement.removeAttribute('style')
  document.documentElement.removeAttribute(ANCHOR_ATTR)
})

const NAVY = { bg: '0 36 73', ink: '255 255 255', ink_muted: '179 189 200', contrast: 15.92, ink_is_light: true }

describe('branding store', () => {
  it('starts as stock', () => {
    const s = useBrandingStore()
    expect(s.productName).toBe('Trinity')
    expect(s.workspaceName).toBe('Trinity Workspace')
    expect(s.logoLightUrl).toBe(null)
    expect(s.customized).toBe(false)
  })

  it('loads and applies the branding', async () => {
    api.get.mockResolvedValue({ data: ACME })
    const s = useBrandingStore()
    await s.load()
    expect(api.get).toHaveBeenCalledWith('/api/branding')
    expect(s.productName).toBe('Acme Agents')
    expect(s.workspaceName).toBe('Acme Agents Workspace')
    expect(s.tagline).toBe('Agents at work')
    expect(s.logoDarkUrl).toBe('/api/branding/assets/logo_dark?v=1')
    expect(getBrandName()).toBe('Acme')
    expect(document.documentElement.style.getPropertyValue(accentVar('600'))).toBe('7 7 7')
    expect(s.loaded).toBe(true)
  })

  it('caches the last branding and applies it before the read returns', async () => {
    api.get.mockResolvedValue({ data: ACME })
    await useBrandingStore().load()
    setActivePinia(createPinia())
    const fresh = useBrandingStore()
    fresh.hydrateFromCache()
    expect(fresh.productName).toBe('Acme Agents')
    expect(JSON.parse(localStorage.getItem(BRANDING_CACHE_KEY)).product_name).toBe('Acme Agents')
  })

  it('a failed read keeps the stock branding', async () => {
    api.get.mockRejectedValue(new Error('network'))
    const s = useBrandingStore()
    await s.load()
    expect(s.productName).toBe('Trinity')
    expect(s.failed).toBe(true)
    expect(s.loaded).toBe(true)
    expect(document.documentElement.style.getPropertyValue(accentVar('600'))).toBe('')
  })

  it('ignores asset URLs that are not branding assets', async () => {
    api.get.mockResolvedValue({ data: { ...ACME, logo_light_url: 'https://evil.example/x.svg', logo_dark_url: null } })
    const s = useBrandingStore()
    await s.load()
    expect(s.logoLightUrl).toBe(null)
  })

  it('clearing the branding restores stock, including the accent', async () => {
    api.get.mockResolvedValue({ data: ACME })
    const s = useBrandingStore()
    await s.load()
    s.apply({ product_name: 'Trinity', customized: false })
    expect(s.productName).toBe('Trinity')
    expect(document.documentElement.style.getPropertyValue(accentVar('600'))).toBe('')
    expect(getBrandName()).toBe('Trinity')
  })

  it('applies an anchor colour and clears it back to the stock page', async () => {
    api.get.mockResolvedValue({ data: { ...ACME, anchor_color: '#002449', anchor: NAVY } })
    const s = useBrandingStore()
    await s.load()
    const root = document.documentElement
    expect(s.anchored).toBe(true)
    expect(s.anchorInkIsLight).toBe(true)
    expect(root.style.getPropertyValue(ANCHOR_VARS.bg)).toBe('0 36 73')
    expect(root.hasAttribute(ANCHOR_ATTR)).toBe(true)
    s.apply({ product_name: 'Trinity', customized: false })
    expect(s.anchored).toBe(false)
    expect(root.style.getPropertyValue(ANCHOR_VARS.bg)).toBe('')
    expect(root.hasAttribute(ANCHOR_ATTR)).toBe(false)
  })

  it('a branded instance with no anchor is not anchored', async () => {
    api.get.mockResolvedValue({ data: ACME })
    const s = useBrandingStore()
    await s.load()
    expect(s.anchored).toBe(false)
    expect(document.documentElement.hasAttribute(ANCHOR_ATTR)).toBe(false)
  })

  it('ignores a malformed anchor payload', async () => {
    api.get.mockResolvedValue({ data: { ...ACME, anchor_color: '#002449', anchor: { ...NAVY, bg: 'red' } } })
    const s = useBrandingStore()
    await s.load()
    expect(s.anchored).toBe(false)
    expect(document.documentElement.hasAttribute(ANCHOR_ATTR)).toBe(false)
  })
})
