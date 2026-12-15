// @vitest-environment jsdom
/**
 * GCHAT-WEBHOOK — `/operations?item=<id>` opens THAT item.
 *
 * The "Answer in Trinity" button on a Google Chat post links here. MOUNTED
 * (#2918): the store is real and fed by the in-memory route
 * (`helpers/fakeOperatorQueue.js`); the cards are a tiny stand-in that keeps
 * the `data-item-id` the view scrolls to.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { shallowMount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { h } from 'vue'

const route = { query: {} }
const replace = vi.fn()
vi.mock('vue-router', () => ({
  useRoute: () => route,
  useRouter: () => ({ replace, push: vi.fn() }),
}))
vi.mock('axios', () => {
  const inst = { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn(), defaults: { headers: { common: {} } },
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } } }
  return { default: { ...inst, create: () => inst } }
})
vi.mock('@/api', () => {
  const inst = { get: vi.fn(() => Promise.resolve({ data: [] })), post: vi.fn(), put: vi.fn(), delete: vi.fn() }
  return { default: inst }
})

import axios from 'axios'
import Operations from '@/views/Operations.vue'
import { useOperatorQueueStore } from '@/stores/operatorQueue'
import { makeQueue, rowsOf } from './helpers/fakeOperatorQueue'

const Card = { props: ['item'], render() { return h('div', { 'data-item-id': this.item.id }, this.item.title) } }

let wrapper
let scrolled

async function mountWith(query, rows) {
  route.query = query
  const queue = makeQueue(rows)
  axios.get.mockImplementation((url, config = {}) =>
    url === '/api/operator-queue' ? queue.get(config.params) : Promise.resolve({ data: {} }))
  const pinia = createPinia()
  setActivePinia(pinia)
  wrapper = shallowMount(Operations, {
    attachTo: document.body,
    global: { plugins: [pinia], stubs: { BoundedRegion: false, QueueCard: Card, ResolvedCard: Card } },
  })
  await flushPromises()
  await flushPromises()
  return useOperatorQueueStore()
}

describe('Operations — ?item= deep link (GCHAT-WEBHOOK)', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    scrolled = []
    Element.prototype.scrollIntoView = function () { scrolled.push(this.getAttribute('data-item-id')) }
  })
  afterEach(() => { wrapper?.unmount(); wrapper = null })

  it('expands, scrolls to and focuses the linked open item, not the first one', async () => {
    const store = await mountWith({ item: 'p-0003' }, rowsOf(5))
    expect(store.expandedItemId).toBe('p-0003')
    expect(scrolled).toEqual(['p-0003'])
    expect(document.activeElement?.getAttribute('data-item-id')).toBe('p-0003')
    expect(wrapper.find('[data-testid="ops-deeplink-note"]').exists()).toBe(false)
  })

  it('a later poll never moves expansion off the linked item', async () => {
    const store = await mountWith({ item: 'p-0004' }, rowsOf(5))
    store.maybeAutoExpand()
    expect(store.expandedItemId).toBe('p-0004')
  })

  it('an item that already ended opens the Resolved tab with a note', async () => {
    await mountWith({ item: 'done-0002' }, [...rowsOf(2), ...rowsOf(3, { prefix: 'done', status: 'responded' })])
    expect(replace).toHaveBeenCalledWith({ query: { item: 'done-0002', tab: 'resolved' } })
    expect(wrapper.find('[data-testid="ops-deeplink-note"]').text()).toMatch(/already been answered/)
    expect(scrolled).toEqual(['done-0002'])
  })

  it('a missing item says so instead of guessing', async () => {
    const store = await mountWith({ item: 'gone-1' }, rowsOf(2))
    expect(wrapper.find('[data-testid="ops-deeplink-note"]').text()).toMatch(/isn't in the queue/)
    expect(store.expandedItemId).toBe('p-0001') // the ordinary auto-expand still applies
  })

  it('without ?item= nothing changes', async () => {
    const store = await mountWith({}, rowsOf(3))
    expect(store.expandedItemId).toBe('p-0001')
    expect(wrapper.find('[data-testid="ops-deeplink-note"]').exists()).toBe(false)
  })
})
