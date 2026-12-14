// @vitest-environment jsdom
/**
 * NAV-SUBTITLE-001 — the admin-set line under the "Trinity" name, MOUNTED
 * through NavBar. The value arrives on the unauthenticated /api/auth/mode read
 * (authStore.navSubtitle); the bar renders it as text, and renders nothing at
 * all when it is empty.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { ref } from 'vue'

vi.mock('vue-router', () => ({
  useRouter: () => ({ currentRoute: ref({ path: '/', fullPath: '/', query: {} }), push: vi.fn() }),
}))
vi.mock('@/utils/websocket', () => ({ useWebSocket: () => ({ isConnected: ref(true) }) }))
vi.mock('@/composables/useBuildInfo', () => ({
  useBuildInfo: () => ({ load: () => Promise.resolve(), info: ref(null), displayVersion: ref(''), isMissing: ref(false) }),
}))
vi.mock('axios', () => {
  const inst = { get: vi.fn(() => Promise.resolve({ data: {} })), post: vi.fn(), put: vi.fn(), delete: vi.fn(),
    defaults: { headers: { common: {} } },
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } } }
  return { default: { ...inst, create: () => inst } }
})
vi.mock('@/api', () => {
  const inst = { get: vi.fn(() => Promise.resolve({ data: {} })), post: vi.fn(), put: vi.fn(), delete: vi.fn() }
  return { default: inst }
})

import axios from 'axios'
import NavBar from '@/components/NavBar.vue'
import { useAuthStore } from '@/stores/auth'

let wrapper

async function mountBar(subtitle) {
  const pinia = createPinia()
  setActivePinia(pinia)
  const auth = useAuthStore()
  auth.user = { username: 'someone', role: 'admin' }
  auth.navSubtitle = subtitle
  wrapper = mount(NavBar, {
    attachTo: document.body,
    global: {
      plugins: [pinia],
      stubs: { RouterLink: { props: ['to'], template: '<a :href="to"><slot /></a>' }, ThemeChoice: true },
    },
  })
  await flushPromises()
  return auth
}

describe('NavBar subtitle (NAV-SUBTITLE-001)', () => {
  beforeEach(() => { globalThis.ResizeObserver = class { observe() {} disconnect() {} } })
  afterEach(() => { wrapper?.unmount(); wrapper = null; document.body.innerHTML = '' })

  it('renders the subtitle under the name', async () => {
    await mountBar('with Acme')
    const line = wrapper.find('[data-testid="nav-subtitle"]')
    expect(line.exists()).toBe(true)
    expect(line.text()).toBe('with Acme')
    // in the brand block, after the title — not a sibling of the nav links
    const brand = wrapper.find('[data-testid="nav-brand"]')
    expect(brand.find('h1').text()).toBe('Trinity')
    expect(brand.find('[data-testid="nav-subtitle"]').exists()).toBe(true)
  })

  it('renders nothing when the subtitle is empty', async () => {
    await mountBar('')
    expect(wrapper.find('[data-testid="nav-subtitle"]').exists()).toBe(false)
  })

  it('treats markup as text, never as HTML', async () => {
    await mountBar('<img src=x onerror=alert(1)>with Acme')
    const line = wrapper.find('[data-testid="nav-subtitle"]')
    expect(line.text()).toBe('<img src=x onerror=alert(1)>with Acme')
    expect(line.find('img').exists()).toBe(false)
  })

  it('follows the store live, so a save in Settings shows at once', async () => {
    const auth = await mountBar('')
    auth.navSubtitle = 'with Acme'
    await flushPromises()
    expect(wrapper.find('[data-testid="nav-subtitle"]').text()).toBe('with Acme')
  })

  it('is small and faded with the title colour, in semantic classes only', async () => {
    await mountBar('with Acme')
    const cls = wrapper.find('[data-testid="nav-subtitle"]').classes()
    expect(cls).toEqual(expect.arrayContaining(['opacity-50', 'whitespace-nowrap', 'forced-colors:opacity-100']))
    // no colour of its own: it inherits the title's
    expect(cls.some((c) => /^(dark:)?text-(gray|white|black|[a-z]+-\d{2,3})/.test(c))).toBe(false)
  })
})

describe('authStore.detectAuthMode carries the subtitle', () => {
  it('reads nav_subtitle from /api/auth/mode, and an older backend reads as none', async () => {
    setActivePinia(createPinia())
    const auth = useAuthStore()
    axios.get.mockResolvedValueOnce({ data: { email_auth_enabled: true, nav_subtitle: 'with Acme' } })
    await auth.detectAuthMode()
    expect(auth.navSubtitle).toBe('with Acme')
    axios.get.mockResolvedValueOnce({ data: { email_auth_enabled: true } })
    await auth.detectAuthMode()
    expect(auth.navSubtitle).toBe('')
  })
})
