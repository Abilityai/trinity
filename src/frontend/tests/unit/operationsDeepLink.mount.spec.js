// @vitest-environment jsdom
/**
 * OPS-001-LINK — `/operations?item=<id>` is a page with THAT item only.
 *
 * The link a person gets in a chat card, an email or a report opens the one
 * item, answerable right there: no tab strip, no list to search. An item that
 * already ended shows its outcome; an unknown id says so and offers the way
 * back. MOUNTED (#2918): the store is real and fed by the in-memory route
 * (`helpers/fakeOperatorQueue.js`) plus `GET /api/operator-queue/{id}`.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { shallowMount, mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { h } from 'vue'

const route = { query: {} }
const replace = vi.fn()
const push = vi.fn()
vi.mock('vue-router', () => ({
  useRoute: () => route,
  useRouter: () => ({ replace, push }),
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
import QueueCard from '@/components/operator/QueueCard.vue'
import { useOperatorQueueStore } from '@/stores/operatorQueue'
import { makeQueue, rowsOf } from './helpers/fakeOperatorQueue'

const Card = {
  props: { item: Object, pinned: Boolean },
  render() { return h('div', { 'data-testid': 'card', 'data-item-id': this.item.id, 'data-pinned': String(!!this.pinned) }, this.item.title) },
}
const Resolved = {
  props: ['item'],
  render() { return h('div', { 'data-testid': 'resolved', 'data-item-id': this.item.id }, this.item.status) },
}

let wrapper

function notFound() {
  return Promise.reject({ response: { status: 404, data: { detail: 'Queue item not found' } } })
}

async function mountWith(query, rows, { byId = {} } = {}) {
  route.query = query
  const queue = makeQueue(rows)
  axios.get.mockImplementation((url, config = {}) => {
    if (url === '/api/operator-queue') return queue.get(config.params)
    const m = url.match(/^\/api\/operator-queue\/([^/]+)$/)
    if (m) {
      const id = decodeURIComponent(m[1])
      const row = byId[id] || queue.rows.find(r => r.id === id)
      return row ? Promise.resolve({ data: { ...row } }) : notFound()
    }
    return Promise.resolve({ data: {} })
  })
  axios.post.mockResolvedValue({ data: {} })
  const pinia = createPinia()
  setActivePinia(pinia)
  wrapper = shallowMount(Operations, {
    attachTo: document.body,
    global: { plugins: [pinia], stubs: { BoundedRegion: false, BaseCard: false, QueueCard: Card, ResolvedCard: Resolved } },
  })
  await flushPromises()
  await flushPromises()
  return useOperatorQueueStore()
}

const itemReads = () => axios.get.mock.calls.filter(([url]) => url.startsWith('/api/operator-queue/'))

describe('Operations — ?item= opens one item on its own page (OPS-001-LINK)', () => {
  beforeEach(() => { vi.clearAllMocks() })
  afterEach(() => { wrapper?.unmount(); wrapper = null })

  it('shows only the linked open item, pinned open, with no tab strip and no list', async () => {
    await mountWith({ tab: 'needs-response', item: 'p-0003' }, rowsOf(5))
    const cards = wrapper.findAll('[data-testid="card"]')
    expect(cards.map(c => c.attributes('data-item-id'))).toEqual(['p-0003'])
    expect(cards[0].attributes('data-pinned')).toBe('true')
    expect(wrapper.findComponent({ name: 'OverflowTabs' }).exists()).toBe(false)
    expect(wrapper.find('[data-testid="ops-focus"]').exists()).toBe(true)
  })

  it('reads an item the list does not hold by id and shows it', async () => {
    const far = rowsOf(1, { prefix: 'far' })[0]
    await mountWith({ item: 'far-0001' }, rowsOf(3), { byId: { 'far-0001': far } })
    expect(itemReads().map(([url]) => url)).toContain('/api/operator-queue/far-0001')
    expect(wrapper.findAll('[data-testid="card"]').map(c => c.attributes('data-item-id'))).toEqual(['far-0001'])
  })

  it('an item that already ended shows its outcome and says it has ended, with no controls', async () => {
    await mountWith({ item: 'done-0002' }, [...rowsOf(2), ...rowsOf(3, { prefix: 'done', status: 'responded' })])
    expect(wrapper.findAll('[data-testid="card"]')).toHaveLength(0)
    expect(wrapper.findAll('[data-testid="resolved"]').map(c => c.attributes('data-item-id'))).toEqual(['done-0002'])
    expect(wrapper.find('[data-testid="ops-deeplink-note"]').text()).toMatch(/already ended/)
  })

  it('an unknown id says it cannot be found and shows no other item', async () => {
    await mountWith({ item: 'gone-1' }, rowsOf(2))
    expect(wrapper.find('[data-testid="ops-focus-missing"]').text()).toMatch(/can't be found/)
    expect(wrapper.findAll('[data-testid="card"]')).toHaveLength(0)
    expect(wrapper.findAll('[data-testid="resolved"]')).toHaveLength(0)
  })

  it('a malformed id is unknown without a request', async () => {
    await mountWith({ item: '../../etc' }, rowsOf(2))
    expect(itemReads()).toHaveLength(0)
    expect(wrapper.find('[data-testid="ops-focus-missing"]').exists()).toBe(true)
  })

  it('"All items" goes back to Needs Response', async () => {
    await mountWith({ item: 'p-0001' }, rowsOf(2))
    await wrapper.find('[data-testid="ops-focus-all"]').trigger('click')
    expect(push).toHaveBeenCalledWith({ query: { tab: 'needs-response' } })
  })

  it('answering on the page turns the card into its outcome in place', async () => {
    const store = await mountWith({ item: 'p-0002' }, rowsOf(3))
    expect(await store.respondToItem('p-0002', 'yes')).toBe(true)
    await flushPromises()
    expect(wrapper.findAll('[data-testid="card"]')).toHaveLength(0)
    expect(wrapper.findAll('[data-testid="resolved"]').map(c => c.attributes('data-item-id'))).toEqual(['p-0002'])
  })

  it('an item read by id alone can be answered too', async () => {
    const far = rowsOf(1, { prefix: 'far' })[0]
    const store = await mountWith({ item: 'far-0001' }, rowsOf(1), { byId: { 'far-0001': far } })
    expect(await store.respondToItem('far-0001', 'yes')).toBe(true)
    expect(axios.post).toHaveBeenCalledWith('/api/operator-queue/far-0001/respond', expect.anything(), expect.anything())
    await flushPromises()
    expect(wrapper.findAll('[data-testid="resolved"]').map(c => c.attributes('data-item-id'))).toEqual(['far-0001'])
  })

  it('a refused answer on an item read by id says it was not recorded and shows the item as it is now', async () => {
    const far = rowsOf(1, { prefix: 'far' })[0]
    const byId = { 'far-0001': far }
    const store = await mountWith({ item: 'far-0001' }, rowsOf(1), { byId })
    // Someone else answered it first: the server refuses, and a re-read shows the outcome.
    byId['far-0001'] = { ...far, status: 'responded', response: 'no' }
    axios.post.mockRejectedValueOnce({ response: { status: 409, data: { detail: 'Item is not pending' } } })
    const readsBefore = itemReads().length
    expect(await store.respondToItem('far-0001', 'yes')).toBe(false)
    await flushPromises()
    expect(itemReads().length).toBeGreaterThan(readsBefore)
    expect(wrapper.find('[data-testid="ops-focus-error"]').text()).toMatch(/not recorded/)
    expect(wrapper.findAll('[data-testid="card"]')).toHaveLength(0)
    expect(wrapper.findAll('[data-testid="resolved"]').map(c => c.attributes('data-item-id'))).toEqual(['far-0001'])
  })

  it('without ?item= the tabs and the list are unchanged', async () => {
    const store = await mountWith({}, rowsOf(3))
    expect(wrapper.find('[data-testid="ops-focus"]').exists()).toBe(false)
    expect(wrapper.findAll('[data-testid="card"]')).toHaveLength(3)
    expect(store.expandedItemId).toBe('p-0001')
    expect(itemReads()).toHaveLength(0)
  })
})

describe('QueueCard pinned (OPS-001-LINK)', () => {
  it('is expanded with its answer controls whatever the store expanded, and cannot be collapsed', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    const item = { ...rowsOf(1)[0], type: 'approval', options: ['Approve', 'Reject'], question: 'Disable it?' }
    const w = mount(QueueCard, { props: { item, pinned: true }, global: { plugins: [pinia] } })
    expect(useOperatorQueueStore().expandedItemId).toBe(null)
    expect(w.find('[data-testid="queue-card-question"]').exists()).toBe(true)
    expect(w.find('[data-testid="approval-send"]').exists()).toBe(true)
    expect(w.find('[aria-label="Collapse"]').exists()).toBe(false)
    w.unmount()
  })
})
