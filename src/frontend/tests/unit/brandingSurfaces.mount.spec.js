// @vitest-environment jsdom
/**
 * BRANDING-001 — the branded surfaces, MOUNTED: the top bar, the sign-in page
 * and the Workspace brand corner. Each renders the stock name and marks when
 * nothing is configured, and the configured name/logos/texts when it is.
 * With an anchor colour the top bar and the sign-in background take it, with
 * the ink the server picked for contrast; without one, both render the exact
 * stock classes.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { ref } from 'vue'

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
vi.mock('vue-router', () => ({
  useRouter: () => ({ currentRoute: ref({ path: '/', fullPath: '/', query: {} }), push: vi.fn(), replace: vi.fn() }),
  useRoute: () => ({ query: {}, path: '/login' }),
}))
vi.mock('@/utils/websocket', () => ({ useWebSocket: () => ({ isConnected: ref(true) }) }))
vi.mock('@/composables/useBuildInfo', () => ({
  useBuildInfo: () => ({ load: () => Promise.resolve(), info: ref(null), displayVersion: ref(''), isMissing: ref(false) }),
}))
vi.mock('axios', () => {
  const inst = { get: vi.fn(() => Promise.resolve({ data: {} })), post: vi.fn(() => Promise.resolve({ data: {} })), put: vi.fn(), delete: vi.fn(),
    defaults: { headers: { common: {} } },
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } } }
  return { default: { ...inst, create: () => inst } }
})
vi.mock('@/api', () => ({ default: { get: vi.fn(() => Promise.resolve({ data: {} })), post: vi.fn(), put: vi.fn(), delete: vi.fn() } }))

import NavBar from '@/components/NavBar.vue'
import Login from '@/views/Login.vue'
import PortalBrand from '@/components/portal/PortalBrand.vue'
import { useAuthStore } from '@/stores/auth'
import { useBrandingStore } from '@/stores/branding'
import stockLogo from '@/assets/trinity-logo.svg'
import stockLogoWhite from '@/assets/trinity-logo-white.svg'

const ACME = {
  product_name: 'Acme Agents', short_name: 'Acme', tagline: 'Agents at work',
  support_url: 'https://help.example.com', footer_text: 'Operated by Acme IT',
  logo_light_url: '/api/branding/assets/logo_light?v=1', logo_dark_url: '/api/branding/assets/logo_dark?v=2',
  favicon_url: null, accent_scale: null, customized: true,
}

let wrapper
let pinia

function setup(branding) {
  pinia = createPinia()
  setActivePinia(pinia)
  const auth = useAuthStore()
  auth.user = { username: 'someone', role: 'admin' }
  if (branding) useBrandingStore().apply(branding)
  return auth
}

const stubs = { RouterLink: { props: ['to'], template: '<a :href="to"><slot /></a>' }, ThemeChoice: true }

beforeEach(() => { globalThis.ResizeObserver = class { observe() {} disconnect() {} } })
afterEach(() => {
  wrapper?.unmount()
  wrapper = null
  document.body.innerHTML = ''
  useBrandingStore().apply(null)
})

describe('NavBar brand', () => {
  it('is stock with nothing configured', async () => {
    setup(null)
    wrapper = mount(NavBar, { attachTo: document.body, global: { plugins: [pinia], stubs } })
    await flushPromises()
    const brand = wrapper.find('[data-testid="nav-brand"]')
    expect(brand.find('h1').text()).toBe('Trinity')
    const imgs = wrapper.findAll('img[data-testid^="nav-logo"]')
    expect(imgs).toHaveLength(2)
    expect(imgs[0].attributes('src')).toBe(stockLogo)
    expect(imgs[1].attributes('src')).toBe(stockLogoWhite)
    expect(imgs[0].attributes('alt')).toBe('Trinity Logo')
  })

  it('shows the configured name and both logo variants', async () => {
    setup(ACME)
    wrapper = mount(NavBar, { attachTo: document.body, global: { plugins: [pinia], stubs } })
    await flushPromises()
    expect(wrapper.find('[data-testid="nav-brand"] h1').text()).toBe('Acme Agents')
    const [light, dark] = wrapper.findAll('img[data-testid^="nav-logo"]')
    expect(light.attributes('src')).toBe(ACME.logo_light_url)
    expect(dark.attributes('src')).toBe(ACME.logo_dark_url)
    expect(light.attributes('alt')).toBe('Acme Agents logo')
    expect(light.classes()).toContain('dark:hidden')
    expect(dark.classes()).toContain('dark:block')
  })

  it('renders a hostile name as text', async () => {
    setup({ ...ACME, product_name: '<img src=x onerror=alert(1)>' })
    wrapper = mount(NavBar, { attachTo: document.body, global: { plugins: [pinia], stubs } })
    await flushPromises()
    expect(wrapper.find('[data-testid="nav-brand"] h1').text()).toBe('<img src=x onerror=alert(1)>')
    expect(wrapper.find('[data-testid="nav-brand"] h1 img').exists()).toBe(false)
  })
})

async function mountLogin(branding) {
  const auth = setup(branding)
  auth.$patch({ modeDetected: true, isLoading: false, emailAuthEnabled: true, emailCodeLoginEnabled: true, emailDeliveryAvailable: true })
  auth.fetchSsoProviders = vi.fn().mockResolvedValue([])
  wrapper = mount(Login, { global: { plugins: [pinia] } })
  await flushPromises()
}

describe('Login brand', () => {
  it('is stock with nothing configured', async () => {
    await mountLogin(null)
    expect(wrapper.find('[data-testid="login-brand-name"]').text()).toBe('Trinity')
    for (const id of ['login-brand-logo', 'login-tagline', 'login-support', 'login-footer']) {
      expect(wrapper.find('[data-testid="' + id + '"]').exists()).toBe(false)
    }
  })

  it('shows the name, logo, tagline, support link and footer', async () => {
    await mountLogin(ACME)
    expect(wrapper.find('[data-testid="login-brand-name"]').text()).toBe('Acme Agents')
    expect(wrapper.find('[data-testid="login-brand-logo"] img').attributes('src')).toBe(ACME.logo_light_url)
    expect(wrapper.find('[data-testid="login-tagline"]').text()).toBe('Agents at work')
    const help = wrapper.find('[data-testid="login-support"]')
    expect(help.attributes('href')).toBe('https://help.example.com')
    expect(help.attributes('rel')).toContain('noopener')
    expect(wrapper.find('[data-testid="login-footer"]').text()).toBe('Operated by Acme IT')
  })
})

describe('Workspace brand corner', () => {
  it('names the product', async () => {
    setup(ACME)
    wrapper = mount(PortalBrand, { global: { plugins: [pinia], stubs } })
    expect(wrapper.text()).toContain('Acme Agents Workspace')
    expect(wrapper.find('[aria-label]').attributes('aria-label')).toBe('Acme Agents Workspace')
    expect(wrapper.findAll('img')[0].attributes('src')).toBe(ACME.logo_light_url)
  })

  it('is "Trinity Workspace" stock', async () => {
    setup(null)
    wrapper = mount(PortalBrand, { global: { plugins: [pinia], stubs } })
    expect(wrapper.text()).toContain('Trinity Workspace')
    expect(wrapper.find('[aria-label]').attributes('aria-label')).toBe('Trinity Workspace')
    expect(wrapper.findAll('img')[0].attributes('src')).toBe(stockLogo)
  })
})

const NAVY = { bg: '0 36 73', ink: '255 255 255', ink_muted: '179 189 200', contrast: 15.92, ink_is_light: true }
const YELLOW = { bg: '255 209 0', ink: '17 24 39', ink_muted: '62 64 38', contrast: 11.2, ink_is_light: false }
const STOCK_NAV = 'bg-white dark:bg-gray-800 shadow dark:shadow-gray-900'
const STOCK_LOGIN = 'min-h-screen flex items-center justify-center bg-gray-50 dark:bg-gray-900'
// Every class and data attribute rendered, so a template comment mentioning the
// anchor does not count — only what reaches the DOM's styling does.
const anchorTraces = (w) => w.findAll('*').flatMap((el) => {
  const attrs = el.attributes()
  return Object.entries(attrs).filter(([k, v]) => (k === 'class' || k.startsWith('data-')) && /anchor/.test(k + ' ' + v))
})

describe('anchor colour', () => {
  it('unset: the top bar and the sign-in page render the stock classes, with nothing anchored', async () => {
    setup(null)
    wrapper = mount(NavBar, { attachTo: document.body, global: { plugins: [pinia], stubs } })
    await flushPromises()
    expect(wrapper.find('nav').attributes('class')).toBe(STOCK_NAV)
    expect(anchorTraces(wrapper)).toEqual([])
    wrapper.unmount()
    await mountLogin(null)
    expect(wrapper.find('div').attributes('class')).toBe(STOCK_LOGIN)
    expect(anchorTraces(wrapper)).toEqual([])
  })

  it('a branded instance without an anchor keeps the stock chrome', async () => {
    setup(ACME)
    wrapper = mount(NavBar, { attachTo: document.body, global: { plugins: [pinia], stubs } })
    await flushPromises()
    expect(wrapper.find('nav').attributes('class')).toBe(STOCK_NAV)
    expect(anchorTraces(wrapper)).toEqual([])
  })

  it('anchored top bar: the anchor ground, its ink, and the logo made for dark backgrounds', async () => {
    setup({ ...ACME, anchor_color: '#002449', anchor: NAVY })
    wrapper = mount(NavBar, { attachTo: document.body, global: { plugins: [pinia], stubs } })
    await flushPromises()
    const nav = wrapper.find('nav')
    expect(nav.classes()).toContain('bg-anchor')
    expect(nav.classes()).not.toContain('bg-white')
    expect(nav.attributes('data-anchored')).toBe('true')
    const brand = wrapper.find('[data-testid="nav-brand"]')
    expect(brand.classes()).toContain('text-anchor-ink')
    expect(brand.classes()).not.toContain('text-gray-900')
    for (const img of wrapper.findAll('img[data-testid^="nav-logo"]')) {
      expect(img.attributes('src')).toBe(ACME.logo_dark_url)
    }
    const theme = wrapper.find('button[title]')
    expect(theme.classes()).toContain('text-anchor-ink-muted')
    expect(theme.classes()).not.toContain('text-gray-500')
  })

  it('a light anchor takes dark ink and the logo made for light backgrounds', async () => {
    setup({ ...ACME, anchor_color: '#ffd100', anchor: YELLOW })
    wrapper = mount(NavBar, { attachTo: document.body, global: { plugins: [pinia], stubs } })
    await flushPromises()
    for (const img of wrapper.findAll('img[data-testid^="nav-logo"]')) {
      expect(img.attributes('src')).toBe(ACME.logo_light_url)
    }
  })

  it('the stock marks follow the ink too', async () => {
    setup({ anchor_color: '#002449', anchor: NAVY, customized: true })
    wrapper = mount(NavBar, { attachTo: document.body, global: { plugins: [pinia], stubs } })
    await flushPromises()
    for (const img of wrapper.findAll('img[data-testid^="nav-logo"]')) {
      expect(img.attributes('src')).toBe(stockLogoWhite)
    }
  })

  it('anchored sign-in page: the anchor background and ink, the sign-in panel stays a surface', async () => {
    await mountLogin({ ...ACME, anchor_color: '#002449', anchor: NAVY })
    const root = wrapper.find('div')
    expect(root.classes()).toContain('bg-anchor')
    expect(root.classes()).not.toContain('bg-gray-50')
    expect(wrapper.find('[data-testid="login-brand-name"]').classes()).toContain('text-anchor-ink')
    expect(wrapper.find('[data-testid="login-tagline"]').classes()).toContain('text-anchor-ink-muted')
    expect(wrapper.find('[data-testid="login-footer"]').classes()).toContain('text-anchor-ink-muted')
    expect(wrapper.find('[data-testid="login-support"]').classes()).toContain('text-anchor-ink')
    for (const img of wrapper.findAll('[data-testid="login-brand-logo"] img')) {
      expect(img.attributes('src')).toBe(ACME.logo_dark_url)
    }
    expect(wrapper.find('[data-testid="login-panel"]').classes()).toContain('bg-white')
  })
})
