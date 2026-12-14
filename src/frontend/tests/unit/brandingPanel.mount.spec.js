// @vitest-environment jsdom
/**
 * BRANDING-001 — Settings → General → Branding, mounted. Opens pre-filled from
 * GET /api/settings/branding, validates the accent and the support URL before
 * sending, saves every field in one PUT and applies the result to the whole UI
 * at once, uploads/removes the logos and favicon, and shows every refusal next
 * to its control.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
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
vi.mock('@/api', () => ({ default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() } }))

import api from '@/api'
import BrandingPanel from '@/components/settings/BrandingPanel.vue'
import { useBrandingStore } from '@/stores/branding'

const LIMITS = { product_name: 40, short_name: 16, tagline: 120, footer_text: 120, support_url: 512, asset_bytes: 524288, asset_dimension: 4096 }
const NONE = { source: 'none', content_type: null, bytes: 0, url: null }
function adminView(values = {}, effective = {}, extra = {}) {
  return {
    values,
    effective: { product_name: 'Trinity', short_name: 'Trinity', tagline: '', support_url: '', footer_text: '',
      accent_color: null, accent_scale: null, accent_closest_step: null, anchor_color: null, anchor: null,
      logo_light_url: null, logo_dark_url: null,
      favicon_url: null, customized: false, ...effective },
    sources: { product_name: 'default', short_name: 'default', tagline: 'default', support_url: 'default', footer_text: 'default', accent_color: 'default', anchor_color: 'default' },
    assets: { logo_light: NONE, logo_dark: NONE, favicon: NONE },
    limits: LIMITS,
    branding_dir_configured: false,
    ...extra,
  }
}

let pinia
async function mountPanel(view = adminView()) {
  pinia = createPinia()
  setActivePinia(pinia)
  api.get.mockResolvedValue({ data: view })
  const w = mount(BrandingPanel, { global: { plugins: [pinia] } })
  await flushPromises()
  return w
}
const field = (w, id) => w.find('[data-testid="branding-' + id + '"] input')

beforeEach(() => { vi.clearAllMocks(); localStorage.clear() })

describe('Branding panel', () => {
  it('shows a skeleton until the settings arrive, then the form pre-filled', async () => {
    pinia = createPinia()
    setActivePinia(pinia)
    let resolve
    api.get.mockReturnValue(new Promise((r) => { resolve = r }))
    const w = mount(BrandingPanel, { global: { plugins: [pinia] } })
    await flushPromises()
    expect(w.find('[aria-busy="true"]').exists()).toBe(true)
    resolve({ data: adminView({ product_name: 'Acme', accent_color: '#e4002b' }) })
    await flushPromises()
    expect(api.get).toHaveBeenCalledWith('/api/settings/branding')
    expect(field(w, 'product_name').element.value).toBe('Acme')
    expect(field(w, 'accent_color').element.value).toBe('#e4002b')
  })

  it('a failed read shows LoadFailed with a retry, not an empty form', async () => {
    pinia = createPinia()
    setActivePinia(pinia)
    api.get.mockRejectedValue({ response: { status: 500 } })
    const w = mount(BrandingPanel, { global: { plugins: [pinia] } })
    await flushPromises()
    expect(w.text()).toContain("Couldn't load the branding settings")
    expect(w.find('[data-testid="branding-product_name"]').exists()).toBe(false)
  })

  it('names where an inherited value comes from', async () => {
    const w = await mountPanel(adminView({}, { tagline: 'from file' }, {
      sources: { product_name: 'default', short_name: 'default', tagline: 'file', support_url: 'default', footer_text: 'default', accent_color: 'default' },
      branding_dir_configured: true,
    }))
    expect(w.find('[data-testid="branding-tagline"]').text()).toContain('from file')
  })

  it('refuses a malformed accent or support URL before sending', async () => {
    const w = await mountPanel()
    await field(w, 'accent_color').setValue('#fff')
    expect(w.find('[data-testid="branding-accent_color"]').text()).toMatch(/six hex digits/i)
    await field(w, 'accent_color').setValue('')
    await field(w, 'support_url').setValue('http://help.example.com')
    expect(w.find('[data-testid="branding-support_url"]').text()).toMatch(/https:\/\//)
    expect(w.find('[data-testid="branding-save"]').attributes('disabled')).toBeDefined()
  })

  it('saves every field in one PUT and applies the result everywhere', async () => {
    const w = await mountPanel()
    api.put.mockResolvedValue({ data: adminView({ product_name: 'Acme' }, { product_name: 'Acme', short_name: 'Acme', customized: true }) })
    await field(w, 'product_name').setValue('  Acme ')
    await w.find('[data-testid="branding-save"]').trigger('click')
    await flushPromises()
    expect(api.put).toHaveBeenCalledWith('/api/settings/branding', {
      product_name: 'Acme', short_name: '', tagline: '', support_url: '', footer_text: '', accent_color: '', anchor_color: '',
    })
    expect(useBrandingStore().productName).toBe('Acme')
  })

  it('shows a refused save next to the control', async () => {
    const w = await mountPanel()
    api.put.mockRejectedValue({ response: { status: 422, data: { detail: 'The tagline is limited to 120 characters (got 130).' } } })
    await field(w, 'tagline').setValue('x')
    await w.find('[data-testid="branding-save"]').trigger('click')
    await flushPromises()
    expect(w.find('[data-testid="branding-save-error"]').text()).toContain('limited to 120')
  })

  it('uploads a logo through the asset route and previews it', async () => {
    const w = await mountPanel()
    api.put.mockResolvedValue({ data: adminView({}, { logo_light_url: '/api/branding/assets/logo_light?v=9', customized: true }, {
      assets: { logo_light: { source: 'setting', content_type: 'image/svg+xml', bytes: 10, url: '/api/branding/assets/logo_light?v=9' }, logo_dark: NONE, favicon: NONE },
    }) })
    const input = w.find('[data-testid="branding-asset-logo_light"] input[type="file"]')
    const file = new File(['<svg/>'], 'logo.svg', { type: 'image/svg+xml' })
    Object.defineProperty(input.element, 'files', { value: [file] })
    await input.trigger('change')
    await flushPromises()
    const [url, body] = api.put.mock.calls[0]
    expect(url).toBe('/api/settings/branding/assets/logo_light')
    expect(body).toBeInstanceOf(FormData)
    expect(body.get('file').name).toBe('logo.svg')
    expect(w.find('[data-testid="branding-asset-logo_light"] img').attributes('src')).toBe('/api/branding/assets/logo_light?v=9')
    expect(useBrandingStore().logoLightUrl).toBe('/api/branding/assets/logo_light?v=9')
  })

  it('refuses an oversized file before uploading it', async () => {
    const w = await mountPanel()
    const input = w.find('[data-testid="branding-asset-favicon"] input[type="file"]')
    const big = new File([new Uint8Array(524289)], 'big.png', { type: 'image/png' })
    Object.defineProperty(input.element, 'files', { value: [big] })
    await input.trigger('change')
    await flushPromises()
    expect(api.put).not.toHaveBeenCalled()
    expect(w.find('[data-testid="branding-asset-error"]').text()).toContain('512 KiB')
  })

  it('shows a refused upload and removes an uploaded asset', async () => {
    const w = await mountPanel(adminView({}, {}, {
      assets: { logo_light: NONE, logo_dark: { source: 'setting', content_type: 'image/png', bytes: 10, url: '/api/branding/assets/logo_dark?v=1' }, favicon: NONE },
    }))
    api.put.mockRejectedValue({ response: { status: 422, data: { detail: 'SVG logos may not carry event handlers (found the onload attribute).' } } })
    const input = w.find('[data-testid="branding-asset-logo_light"] input[type="file"]')
    Object.defineProperty(input.element, 'files', { value: [new File(['x'], 'x.svg', { type: 'image/svg+xml' })] })
    await input.trigger('change')
    await flushPromises()
    expect(w.find('[data-testid="branding-asset-error"]').text()).toContain('event handlers')
    api.delete.mockResolvedValue({ data: adminView() })
    await w.find('[data-testid="branding-asset-logo_dark"] [data-testid="branding-remove"]').trigger('click')
    await flushPromises()
    expect(api.delete).toHaveBeenCalledWith('/api/settings/branding/assets/logo_dark')
  })

  it('edits the anchor colour with a live ink and contrast preview, and saves it', async () => {
    const navy = { bg: '0 36 73', ink: '255 255 255', ink_muted: '179 189 200', contrast: 15.92, muted_contrast: 8.4, ink_is_light: true }
    const w = await mountPanel(adminView({ anchor_color: '#002449' }, { anchor_color: '#002449', anchor: navy, customized: true }))
    expect(field(w, 'anchor_color').element.value).toBe('#002449')
    const preview = () => w.find('[data-testid="branding-anchor-preview"]')
    expect(preview().text()).toMatch(/white text/i)
    expect(preview().text()).toMatch(/1[0-9]\.\d:1/)
    await field(w, 'anchor_color').setValue('#ffd100')
    expect(preview().text()).toMatch(/dark text/i)
    await field(w, 'anchor_color').setValue('#fff')
    expect(w.find('[data-testid="branding-anchor_color"]').text()).toMatch(/six hex digits/i)
    expect(preview().exists()).toBe(false)
    expect(w.find('[data-testid="branding-save"]').attributes('disabled')).toBeDefined()
    await field(w, 'anchor_color').setValue('#004677')
    api.put.mockResolvedValue({ data: adminView({ anchor_color: '#004677' }, { anchor_color: '#004677', anchor: navy, customized: true }) })
    await w.find('[data-testid="branding-save"]').trigger('click')
    await flushPromises()
    expect(api.put.mock.calls[0][1].anchor_color).toBe('#004677')
    expect(useBrandingStore().anchored).toBe(true)
  })

  it('no anchor shows no preview', async () => {
    const w = await mountPanel()
    expect(field(w, 'anchor_color').element.value).toBe('')
    expect(w.find('[data-testid="branding-anchor-preview"]').exists()).toBe(false)
  })
})
