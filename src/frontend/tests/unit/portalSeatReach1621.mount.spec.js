// @vitest-environment jsdom
/**
 * trinity-enterprise#1621 — a seated person sees, on the agent's Info tab, what
 * their seat gives them there ("Your access").
 *
 * The agent page payload carries `works_in_full`: true (the agent works in full
 * for them), false (their seat would, and the owner's switch is off), null
 * (anyone else, or a value the server could not read). Only true and false
 * render; null and an absent field render nothing, so a fault makes no claim.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { mount, shallowMount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'

vi.mock('@/stores/auth', () => ({
  useAuthStore: () => ({ isAuthenticated: true, authHeader: {}, logout: vi.fn() }),
}))
vi.mock('axios', () => {
  const mk = () => ({
    get: vi.fn(async () => ({ data: {} })), post: vi.fn(), put: vi.fn(), delete: vi.fn(),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    defaults: { headers: { common: {} } },
  })
  return {
    default: Object.assign(
      { get: vi.fn(async () => ({ data: {} })), post: vi.fn(), put: vi.fn(), delete: vi.fn(), create: mk },
      { interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
        defaults: { headers: { common: {} } } },
    ),
  }
})

import PortalAgentReach from '@/components/portal/PortalAgentReach.vue'
import PortalAgentDetails from '@/components/portal/PortalAgentDetails.vue'
import PortalMessageAttachments from '@/components/portal/PortalMessageAttachments.vue'
import { _resetThumbnails } from '@/components/portal/portalMessageAttachments'
import { portalHttp, useClientPortalStore } from '@/stores/clientPortal'
import { clearPortalAgentPageCache } from '@/composables/usePortalAgentPage'

globalThis.ResizeObserver = globalThis.ResizeObserver || class { observe() {} unobserve() {} disconnect() {} }

const FULL = "You have a seat on this agent, so it works in full for you: it does for you what it does for its " +
  "owner. That includes the agent's secrets, such as its .env file, even though you cannot open them " +
  "yourself in Files. Through Trinity, it cannot change its own settings, credentials or " +
  "sharing for you: ask the agent's owner for that. It can set up a schedule for you here; the schedule " +
  'is yours and ends with your seat.'
const OFF = "You have a seat on this agent, but its owner has turned off full work for seated people here."
const OFF_RUNS = OFF + " It works for you as for anyone it is shared with: it runs only the commands its owner " +
  'allows for everyone.'
const OFF_REFUSED = OFF + ' Until the owner turns it back on, this agent does not take your messages.'

describe('the "Your access" block', () => {
  it('says the agent works in full, word for word', () => {
    const w = mount(PortalAgentReach, { props: { worksInFull: true } })
    expect(w.find('h2').text()).toBe('Your access')
    expect(w.find('[data-testid="portal-agent-reach-full"]').text()).toBe(FULL)
    expect(w.text()).not.toContain('turned off')
  })

  it.each([
    ['the turn runs', true, OFF_RUNS],
    ['the turn is refused', false, OFF_REFUSED],
    ['the server could not tell', null, OFF],
    ['the field is absent', undefined, OFF],
  ])('says the owner turned it off, word for word: %s', (_case, turnRuns, expected) => {
    const w = mount(PortalAgentReach, { props: { worksInFull: false, turnRuns } })
    expect(w.find('h2').text()).toBe('Your access')
    expect(w.find('[data-testid="portal-agent-reach-off"]').text()).toBe(expected)
    expect(w.text()).not.toContain('works in full for you')
  })

  it.each([[null], [undefined]])('renders nothing for %s', (value) => {
    const w = mount(PortalAgentReach, { props: { worksInFull: value } })
    expect(w.find('[data-testid="portal-agent-reach"]').exists()).toBe(false)
    expect(w.text()).toBe('')
  })

  it('renders nothing when the prop is left out', () => {
    const w = mount(PortalAgentReach)
    expect(w.find('[data-testid="portal-agent-reach"]').exists()).toBe(false)
  })

  it('names no seat kind', () => {
    for (const props of [{ worksInFull: true }, { worksInFull: false, turnRuns: true }, { worksInFull: false, turnRuns: false }]) {
      const text = mount(PortalAgentReach, { props }).text()
      expect(text).not.toMatch(/primary|approver|collaborator|viewer/i)
    }
  })
})

describe('while the owner keeps files or tools (trinity-enterprise#1636)', () => {
  const KEPT = 'Its owner has kept some files and tools for themselves. If you ask for one, the agent tells you.'
  const REFUSED = 'Its owner has kept some files and tools for themselves, and this agent cannot keep them out of a ' +
    'conversation with you. Until its owner changes that, it does not take your messages.'
  // The words in reading order, whatever whitespace the template leaves between blocks.
  const read = (w) => w.text().replace(/\s+/g, ' ').replace('Your access ', 'Your access')
    .replace(`${OFF_RUNS} `, OFF_RUNS)
  const block = (props) => mount(PortalAgentReach, { props: { ownerKeeps: true, turnRuns: true, ...props } })

  it('a seated person is no longer told that the reach includes the secrets', () => {
    const w = block({ worksInFull: true })
    expect(w.find('[data-testid="portal-agent-reach-full"]').text()).not.toContain('.env')
    expect(w.find('[data-testid="portal-agent-reach-full"]').text()).toContain('it works in full for you')
    expect(w.find('[data-testid="portal-agent-reach-kept"]').text()).toBe(KEPT)
  })

  it('a shared person reads the same sentence under the same heading', () => {
    const w = block({ worksInFull: null })
    expect(read(w)).toBe(`Your access${KEPT}`)
  })

  it('a seated person held back reads both', () => {
    const w = block({ worksInFull: false })
    expect(read(w)).toBe(`Your access${OFF_RUNS}${KEPT}`)
  })

  it.each([[true], [false], [null]])('an agent that refuses the turn says only that (seat %s)', (worksInFull) => {
    expect(read(block({ worksInFull, turnRuns: false }))).toBe(`Your access${REFUSED}`)
  })

  it.each([[false], [null], [undefined]])('ownerKeeps %s adds nothing', (ownerKeeps) => {
    expect(block({ ownerKeeps, worksInFull: null }).text()).toBe('')
    expect(read(block({ ownerKeeps, worksInFull: true }))).toBe(`Your access${FULL}`)
  })
})

describe('the Info tab passes the page payload through', () => {
  let router
  beforeEach(() => {
    setActivePinia(createPinia())
    clearPortalAgentPageCache()
    router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:p(.*)*', component: { template: '<div />' } }] })
  })

  async function details(payload) {
    const store = useClientPortalStore()
    store.fetchAgentPage = vi.fn(async () => payload)
    const w = shallowMount(PortalAgentDetails, {
      props: { agentName: 'scout', agent: { name: 'scout' }, threads: [] },
      global: { plugins: [router] },
    })
    await flushPromises()
    return w
  }

  it.each([[true], [false], [null]])('works_in_full %s reaches the block', async (value) => {
    const w = await details({ agent_name: 'scout', header: { name: 'scout' }, works_in_full: value })
    expect(w.findComponent(PortalAgentReach).props('worksInFull')).toBe(value)
  })

  it.each([[true], [false], [null]])('owner_keeps %s reaches the block', async (value) => {
    const w = await details({ agent_name: 'scout', header: { name: 'scout' }, owner_keeps: value })
    expect(w.findComponent(PortalAgentReach).props('ownerKeeps')).toBe(value)
  })

  it.each([[true], [false], [null]])('turn_runs %s reaches the block', async (value) => {
    const w = await details({ agent_name: 'scout', header: { name: 'scout' }, works_in_full: false, turn_runs: value })
    expect(w.findComponent(PortalAgentReach).props('turnRuns')).toBe(value)
  })

  it('a payload without the field passes null', async () => {
    const w = await details({ agent_name: 'scout', header: { name: 'scout' } })
    expect(w.findComponent(PortalAgentReach).props('worksInFull')).toBe(null)
    expect(w.findComponent(PortalAgentReach).props('turnRuns')).toBe(null)
  })

  it('sits under the description and above the role card', async () => {
    const w = await details({ agent_name: 'scout', header: { name: 'scout', description: 'd' }, works_in_full: true })
    const html = w.html()
    const reach = html.indexOf('portal-agent-reach-stub')
    expect(reach).toBeGreaterThan(html.indexOf('>d</p>'))
    expect(reach).toBeLessThan(html.indexOf('portal-agent-role-stub'))
  })
})

/**
 * The next person in the same tab. The page payload is cached for 30 s in a
 * module-level map, and the panel's other parts (memory, role card, decisions,
 * suggestions, autonomy, reports) are held in the store by agent name. All of
 * it is one person's view, so none of it may outlive their session.
 */
describe('the next person in the same tab never sees the previous one\'s', () => {
  let router
  let store
  const pageOf = (value) => vi.fn(async () => ({ agent_name: 'scout', header: { name: 'scout' }, works_in_full: value }))
  beforeEach(() => {
    setActivePinia(createPinia())
    clearPortalAgentPageCache()
    localStorage.clear()
    router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:p(.*)*', component: { template: '<div />' } }] })
    store = useClientPortalStore()
    store.portalToken = 'person-a'
  })

  const mountPanel = () => shallowMount(PortalAgentDetails, {
    props: { agentName: 'scout', agent: { name: 'scout' }, threads: [] },
    global: { plugins: [router] },
  })
  const shown = (w) => w.findComponent(PortalAgentReach).props('worksInFull')

  const WAYS_OUT = [
    ['the sign-out button', () => store.signOutEverywhere()],
    ['an expired session (a 401 that ends it)', () => store.endSession({ expired: true })],
    ['another sign-in in this tab', () => store.signOut()],
    ['a client sign-in with no sign-out before it', () => {
      portalHttp.post.mockResolvedValueOnce({ data: { token: 'person-b', email: 'b@example.com' } })
      return store.verifyCode('b@example.com', '123456')
    }],
  ]

  it.each(WAYS_OUT)('%s: one request, and nothing of the first person', async (_way, leave) => {
    store.fetchAgentPage = pageOf(true)
    const a = mountPanel()
    await flushPromises()
    expect(shown(a)).toBe(true)
    a.unmount()

    await leave()
    store.portalToken = 'person-b'
    store.fetchAgentPage = pageOf(null)
    const b = mountPanel()
    expect(shown(b)).toBe(null)          // the first paint too, before the request answers
    await flushPromises()
    expect(shown(b)).toBe(null)
    expect(store.fetchAgentPage).toHaveBeenCalledTimes(1)
  })

  // The conversation's two: a picture kept by agent and file name, and the files
  // sent to an agent that would go along into a room.
  const EVERY_WAY = [...WAYS_OUT, ['another account taken over from a second tab', () => store.dropPersonViews({ reload: true })]]

  describe('in the conversation', () => {
    const IMG = { filename: 'photo.png', mime_type: 'image/png' }
    const realUrl = { create: URL.createObjectURL, revoke: URL.revokeObjectURL }
    beforeEach(() => {
      _resetThumbnails()
      URL.createObjectURL = vi.fn((blob) => `blob:${blob.who}`)
      URL.revokeObjectURL = vi.fn()
    })
    afterEach(() => { URL.createObjectURL = realUrl.create; URL.revokeObjectURL = realUrl.revoke })

    const message = (loadBlob) => mount(PortalMessageAttachments, {
      props: { attachments: [IMG], agentName: 'scout', loadBlob },
    })
    const picture = (w) => w.find('img').attributes('src')

    it.each(EVERY_WAY)("%s: the same file name shows the new person's own picture", async (_way, leave) => {
      const a = message(async () => ({ who: 'A' }))
      await flushPromises()
      expect(picture(a)).toBe('blob:A')
      a.unmount()
      await leave()
      const ownRead = vi.fn(async () => ({ who: 'B' }))
      const b = message(ownRead)
      await flushPromises()
      expect(picture(b)).toBe('blob:B')
      expect(ownRead).toHaveBeenCalledTimes(1)
      expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:A')
    })

    it("the first person's failed read does not forget the next one's picture", async () => {
      let fail
      const a = message(() => new Promise((_resolve, reject) => { fail = reject }))
      await flushPromises()
      a.unmount()
      store.signOut()
      const b = message(async () => ({ who: 'B' }))
      await flushPromises()
      fail(new Error('401'))
      await flushPromises()
      const again = vi.fn(async () => ({ who: 'B2' }))
      const reopened = message(again)
      await flushPromises()
      expect(picture(b)).toBe('blob:B')
      expect(picture(reopened)).toBe('blob:B')
      expect(again).not.toHaveBeenCalled()
    })

    it.each(EVERY_WAY)('%s: no waiting file goes into a room for the next person', async (_way, leave) => {
      store.noteUploadForCarry('scout', new File(['a'], 'of-person-a.pdf'))
      expect(store.carryableUploadsFor('scout')).toHaveLength(1)
      await leave()
      expect(store.carryableUploadsFor('scout')).toEqual([])
    })

    it('an upload that finishes after the sign-out waits for nobody', async () => {
      let done
      portalHttp.post.mockReturnValueOnce(new Promise((resolve) => { done = resolve }))
      const upload = store.uploadDocument('scout', new File(['a'], 'of-person-a.pdf'))
      store.signOut()
      done({ data: { ok: true } })
      await upload
      expect(store.carryableUploadsFor('scout')).toEqual([])
    })

    it('the same person still keeps both', async () => {
      message(async () => ({ who: 'A' }))
      await flushPromises()
      const again = vi.fn()
      const w = message(again)
      await flushPromises()
      expect(picture(w)).toBe('blob:A')
      expect(again).not.toHaveBeenCalled()
      portalHttp.post.mockResolvedValueOnce({ data: { ok: true } })
      await store.uploadDocument('scout', new File(['a'], 'mine.pdf'))
      expect(store.carryableUploadsFor('scout')).toHaveLength(1)
    })
  })

  it('a request that answers after the sign-out is dropped', async () => {
    let answer
    store.fetchAgentPage = vi.fn(() => new Promise((resolve) => { answer = resolve }))
    const a = mountPanel()
    await flushPromises()
    a.unmount()
    store.signOut()
    answer({ agent_name: 'scout', header: { name: 'scout' }, works_in_full: true })
    await flushPromises()

    store.portalToken = 'person-b'
    store.fetchAgentPage = pageOf(null)
    const b = mountPanel()
    expect(shown(b)).toBe(null)
    await flushPromises()
    expect(store.fetchAgentPage).toHaveBeenCalledTimes(1)
  })

  it('an open panel drops the page on a switch in place, and reads it again', async () => {
    store.fetchAgentPage = pageOf(true)
    const w = mountPanel()
    await flushPromises()
    expect(shown(w)).toBe(true)
    let answer
    store.fetchAgentPage = vi.fn(() => new Promise((resolve) => { answer = resolve }))
    store.dropPersonViews({ reload: true })
    await flushPromises()
    expect(shown(w)).toBe(null)
    expect(store.fetchAgentPage).toHaveBeenCalledTimes(1)
    answer({ agent_name: 'scout', header: { name: 'scout' }, works_in_full: false })
    await flushPromises()
    expect(shown(w)).toBe(false)
  })

  it('the first person\'s late answer never reaches a panel the next one is reading', async () => {
    const answers = []
    store.fetchAgentPage = vi.fn(() => new Promise((resolve) => { answers.push(resolve) }))
    const w = mountPanel()
    await flushPromises()
    store.dropPersonViews({ reload: true })
    await flushPromises()
    const page = (value) => ({ agent_name: 'scout', header: { name: 'scout' }, works_in_full: value })
    answers[1](page(null))
    await flushPromises()
    answers[0](page(true))
    await flushPromises()
    expect(shown(w)).toBe(null)
  })

  it('an open panel sends nothing when the session is simply over', async () => {
    store.fetchAgentPage = pageOf(true)
    const w = mountPanel()
    await flushPromises()
    store.fetchAgentPage = pageOf(true)
    store.endSession({ expired: true })
    await flushPromises()
    expect(shown(w)).toBe(null)
    expect(store.fetchAgentPage).not.toHaveBeenCalled()
  })

  it('the same person reopening the panel still reads the cache', async () => {
    store.fetchAgentPage = pageOf(true)
    mountPanel()
    await flushPromises()
    const again = mountPanel()
    expect(shown(again)).toBe(true)
    await flushPromises()
    expect(store.fetchAgentPage).toHaveBeenCalledTimes(1)
  })

  const HELD = {
    memory: { memoryAgent: 'scout', memory: { notes: 'about person A', writes: [] }, memoryLoaded: true },
    role: { roleAgent: 'scout', role: { role: { name: 'A' } }, roleLoaded: true },
    decisions: { decisionsAgent: 'scout', decisions: { decisions: ['A'] }, decisionsLoaded: true },
    suggestions: { suggestionsAgent: 'scout', suggestions: { items: ['A'] }, suggestionsLoaded: true, suggestionsFetchedAt: Date.now() },
    autonomy: { autonomyAgent: 'scout', autonomy: { classes: ['A'] }, autonomyLoaded: true },
    reports: { reportsAgent: 'scout', reports: [{ id: 'A' }], reportsLoaded: true, reportPayloads: { A: {} } },
  }
  it.each(Object.keys(HELD))('%s held in the store goes with the session', (part) => {
    store.$patch(HELD[part])
    store.signOut()
    expect(store[`${part}Agent`]).toBe(null)
    expect(store[`${part}Loaded`]).toBe(false)
    expect(store[part]).toEqual(part === 'reports' ? [] : null)
  })

  it('a switch in place reads each held part again for the new person, and only those', () => {
    const loads = ['Memory', 'Role', 'Decisions', 'Suggestions', 'Autonomy', 'Reports']
    for (const name of loads) store[`loadAgent${name}`] = vi.fn()
    store.$patch({ ...HELD.memory, ...HELD.role })
    store.dropPersonViews({ reload: true })
    expect(store.memory).toBe(null)
    expect(store.loadAgentMemory).toHaveBeenCalledWith('scout')
    expect(store.loadAgentRole).toHaveBeenCalledWith('scout')
    for (const name of loads.slice(2)) expect(store[`loadAgent${name}`]).not.toHaveBeenCalled()
  })
})
