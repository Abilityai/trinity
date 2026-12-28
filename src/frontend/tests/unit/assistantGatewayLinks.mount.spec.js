// @vitest-environment jsdom
/**
 * The assistant panel shows addresses its gateway sends: the trial terms, the
 * subscription terms, the full terms on the sign-in step, and the checkout
 * page. Each becomes a link (or opens) only when it is a web address
 * (`utils/webLink.js::webLink`), and then as the browser reads it; anything
 * else is no link and opens nothing.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

let status
let checkoutUrl

vi.mock('@/api', () => {
  const respond = (url) => {
    if (url === '/api/enterprise/assistant/status') return { subscribing: true, plan_offered: 'grow', ...status }
    if (url === '/api/enterprise/assistant/subscription/start') {
      return { plan: 'grow', billing: 'unbilled', checkout_url: checkoutUrl, email: 'ada@example.com' }
    }
    if (url === '/api/enterprise/onboarding/checklist') return {}
    if (url === '/api/agents') return []
    return {}
  }
  const client = {
    get: vi.fn(async (url) => ({ data: respond(url) })),
    post: vi.fn(async (url) => ({ data: respond(url) })),
    put: vi.fn(async (url) => ({ data: respond(url) })),
    delete: vi.fn(async (url) => ({ data: respond(url) })),
  }
  return { default: client }
})
vi.mock('vue-router', () => ({ useRoute: () => ({ path: '/', params: {}, query: {} }), useRouter: () => ({ push: async () => {} }) }))
vi.mock('@/stores/agents', () => ({ useAgentsStore: () => ({ fetchAgents: async () => {} }) }))

import AssistantWidget from '@/components/assistant/AssistantWidget.vue'
import { useAssistantStore } from '@/stores/assistant'

// A web address written in mixed case is bound as the browser reads it.
const WEB = 'HTTPS://Terms.Example/Pro'
const WEB_READ = 'https://terms.example/Pro'
const NOT_WEB = ['data:text/plain,hello', 'file:///etc/hosts', 'ftp://terms.example/pro', '//terms.example/pro']

const AGREED = { available: true, contacted: true, reachable: true, plan: 'free', email: null, allowance: null, trial_terms: { version: 't0', url: '', accepted: 't0' }, profile_known: true }

describe('addresses the assistant gateway sends', () => {
  let wrapper
  let store

  const mountPanel = async () => {
    store = useAssistantStore()
    await store.loadStatus()
    wrapper = mount(AssistantWidget, {
      attachTo: document.body,
      global: { stubs: {
        ChatBubble: { props: ['role', 'content'], template: '<div class="bubble">{{ content }}</div>' },
        HelpChatWidget: { template: '<div></div>' },
      } },
    })
    await wrapper.get('[data-testid="assistant-launcher"]').trigger('click')
    await flushPromises()
  }
  /** The element with this test id: its tag and its href (null when none). */
  const shown = (testid) => {
    const el = wrapper.get(`[data-testid="${testid}"]`).element
    return { tag: el.tagName, href: el.getAttribute('href') }
  }

  beforeEach(() => {
    status = { ...AGREED }
    checkoutUrl = null
    localStorage.clear()
    sessionStorage.clear()
    setActivePinia(createPinia())
  })
  afterEach(() => {
    wrapper?.unmount()
    wrapper = null
    vi.restoreAllMocks()
  })

  describe('trial terms, before anything is agreed', () => {
    const withTrialTerms = async (url) => {
      status = { ...AGREED, contacted: false, plan: null, trial_terms: { version: 't0', url, accepted: null } }
      await mountPanel()
      expect(wrapper.find('[data-testid="assistant-terms-first"]').exists()).toBe(true)
    }

    it('links a web address', async () => {
      await withTrialTerms(WEB)
      expect(shown('assistant-terms-link')).toEqual({ tag: 'A', href: WEB_READ })
    })

    it.each(NOT_WEB)('does not link %s', async (url) => {
      await withTrialTerms(url)
      expect(shown('assistant-terms-link')).toEqual({ tag: 'BUTTON', href: null })
    })
  })

  describe('subscription terms', () => {
    const withSubTerms = async (url) => {
      await mountPanel()
      store.account = { ...store.account, step: 'sub-terms', byCode: true, stuck: false, ticked: false,
        subTerms: { version: 's1', title: 'Subscription terms', url, text: '' } }
      await flushPromises()
    }

    it('links a web address', async () => {
      await withSubTerms(WEB)
      expect(shown('assistant-sub-terms-link')).toEqual({ tag: 'A', href: WEB_READ })
    })

    it.each(NOT_WEB)('does not link %s', async (url) => {
      await withSubTerms(url)
      expect(wrapper.find('[data-testid="assistant-sub-terms-link"]').exists()).toBe(false)
      expect(wrapper.get('[data-testid="assistant-account"]').find('a[href]').exists()).toBe(false)
    })
  })

  describe('full terms on the sign-in step', () => {
    const withFullTerms = async (url) => {
      await mountPanel()
      store.account = { ...store.account, step: 'code', email: 'ada@example.com', terms: { version: 't1', url } }
      await flushPromises()
    }

    it('links a web address', async () => {
      await withFullTerms(WEB)
      expect(shown('assistant-full-terms-link')).toEqual({ tag: 'A', href: WEB_READ })
    })

    it.each(NOT_WEB)('does not link %s', async (url) => {
      await withFullTerms(url)
      expect(shown('assistant-full-terms-link')).toEqual({ tag: 'BUTTON', href: null })
    })
  })

  describe('checkout page after subscribing', () => {
    const subscribeWith = async (url) => {
      checkoutUrl = url
      const opened = vi.spyOn(window, 'open').mockImplementation(() => null)
      await mountPanel()
      store.account = { ...store.account, step: 'subscribe' }
      await flushPromises()
      await wrapper.get('[data-testid="assistant-subscribe"]').trigger('click')
      await flushPromises()
      return opened
    }

    it('opens a web address in a new tab', async () => {
      const opened = await subscribeWith(WEB)
      expect(opened).toHaveBeenCalledTimes(1)
      expect(opened.mock.calls[0][0]).toBe(WEB_READ)
      expect(opened.mock.calls[0][1]).toBe('_blank')
    })

    it.each(NOT_WEB)('opens nothing for %s', async (url) => {
      const opened = await subscribeWith(url)
      expect(opened).not.toHaveBeenCalled()
    })
  })
})
