// @vitest-environment jsdom
/**
 * An operator-queue ask's `context` values are agent-written. The queue card's
 * details and the detail panel show each value, and link it only when it is a
 * web address (`utils/webLink.js::webLink`); anything else stays text.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick, reactive } from 'vue'

vi.mock('vue-router', () => ({
  useRoute: () => ({ query: { tab: 'ops' } }),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}))
vi.mock('@/utils/boundedHttp', () => ({
  http: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}))
vi.mock('axios', () => {
  const mk = () => ({
    get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn(),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    defaults: { headers: { common: {} } },
  })
  return {
    default: Object.assign(
      { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn(), create: mk },
      { interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
        defaults: { headers: { common: {} } } },
    ),
  }
})

import QueueCard from '@/components/operator/QueueCard.vue'
import QueueItemDetail from '@/components/operator/QueueItemDetail.vue'
import { useOperatorQueueStore } from '@/stores/operatorQueue'

const CONTEXT = {
  runbook: 'https://example.com/runbook',
  attachment: 'data:text/plain,hello',
  share: '//example.com/elsewhere',
  path: '/agents/report-agent',
}
const ITEM = {
  id: 'q1', agent_name: 'agent-a', type: 'approval', status: 'pending', priority: 'high',
  title: 'Approve the budget', question: 'Release it?', options: ['Approve', 'Reject'],
  context: CONTEXT, created_at: '2026-12-01T10:00:00Z',
}

/** Each context value as shown: its text, and the href when it is a link. */
function shown(root) {
  const out = {}
  for (const value of Object.values(CONTEXT)) {
    const node = [...root.querySelectorAll('a, span, dd')].find((el) => el.textContent.trim() === value && el.children.length === 0)
    expect(node, value).toBeTruthy()
    out[value] = node.tagName === 'A' ? node.getAttribute('href') : null
  }
  return out
}

const EXPECTED = {
  'https://example.com/runbook': 'https://example.com/runbook',
  'data:text/plain,hello': null,
  '//example.com/elsewhere': null,
  '/agents/report-agent': null,
}

let wrapper
beforeEach(() => {
  document.body.innerHTML = ''
  setActivePinia(createPinia())
})
afterEach(() => { wrapper?.unmount(); wrapper = null })

describe('ask context values', () => {
  it('the queue card links only the web address', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    const store = useOperatorQueueStore()
    wrapper = mount(QueueCard, { props: { item: ITEM }, global: { plugins: [pinia], stubs: { AgentAvatar: true } } })
    store.expandedItemId = 'q1'
    await nextTick()
    const toggle = wrapper.findAll('button').find((b) => b.text().includes('Show details'))
    await toggle.trigger('click')
    await nextTick()
    expect(shown(wrapper.element)).toEqual(EXPECTED)
  })

  it('the detail panel links only the web address', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    const store = useOperatorQueueStore()
    store.selectedItem = reactive({ ...ITEM })
    store.selectedItemId = 'q1'
    wrapper = mount(QueueItemDetail, { global: { plugins: [pinia], stubs: { AgentAvatar: true } } })
    await nextTick()
    expect(shown(wrapper.element)).toEqual(EXPECTED)
  })
})
