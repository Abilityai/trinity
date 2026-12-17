// @vitest-environment jsdom
/**
 * #5126 — List and Timeline leave room at the end of their scroll.
 *
 * On a phone the getting-started card floats over the bottom-left of both
 * views, so at the end of the scroll the last rows sat under it with nowhere
 * to go. Each view ends its scrolling content with a spacer as tall as the
 * page asks (`--pane-end-room`, set on the Dashboard's column from the card's
 * measured height: dashboardCorner5126.mount.spec.js). Nothing is asked from
 * 768 px up (`md:hidden`), and with nothing asked it is 0 px tall.
 *
 * Mounted (#2918): the two real panes. jsdom has no layout, so what is pinned
 * is that the spacer exists, reads the page's variable, is drawn on phones
 * only, and is INSIDE the element that scrolls, after the rows.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }) }))
vi.mock('axios', () => {
  const inst = {
    get: vi.fn(() => Promise.resolve({ data: {} })),
    post: vi.fn(() => Promise.resolve({ data: {} })),
    put: vi.fn(() => Promise.resolve({ data: {} })),
    delete: vi.fn(() => Promise.resolve({ data: {} })),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    defaults: { headers: { common: {} } },
  }
  return { default: Object.assign(inst, { create: () => inst }) }
})

import AgentListPanel from '@/components/AgentListPanel.vue'
import ReplayTimeline from '@/components/ReplayTimeline.vue'

const AGENTS = [
  { name: 'alpha', status: 'running', runtime: 'claude-code', tags: [], is_owner: true },
  { name: 'omega', status: 'running', runtime: 'claude-code', tags: [], is_owner: true },
]
const STUBS = { AgentAvatar: true, RuntimeBadge: true, RunningStateToggle: true, AutonomyToggle: true, CapacityMeter: true, RouterLink: true }

let wrapper
beforeEach(() => setActivePinia(createPinia()))
afterEach(() => wrapper?.unmount())

const spacers = () => wrapper.findAll('[data-testid="pane-end-room"]')
function expectPhoneOnlyRoom(spacer) {
  expect(spacer.classes()).toEqual(expect.arrayContaining(['h-[var(--pane-end-room,0px)]', 'md:hidden']))
  expect(spacer.attributes('aria-hidden')).toBe('true')
  expect(spacer.text()).toBe('')
}

describe('#5126 — the List leaves room at the end of its scroll', () => {
  it('one spacer, the last thing in the element that scrolls, after the last row', async () => {
    wrapper = mount(AgentListPanel, { props: { agents: AGENTS }, global: { stubs: STUBS } })
    await flushPromises()
    expect(spacers().length).toBe(1)
    const spacer = spacers()[0]
    expectPhoneOnlyRoom(spacer)

    // The panel's root is the scroll container (h-full overflow-y-auto).
    const scroller = wrapper.find('div.h-full.overflow-y-auto').element
    expect(wrapper.findAll('div')[0].element).toBe(scroller)
    expect(scroller.lastElementChild).toBe(spacer.element)
    const lastRow = wrapper.find('[data-agent="omega"]').element
    expect(lastRow.compareDocumentPosition(spacer.element) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  })
})

describe('#5126 — the Timeline leaves room at the end of its scroll', () => {
  it('one spacer, inside the element that scrolls, under the last agent\'s row', async () => {
    // A time range, so the rows are drawn (no range: no rows).
    const end = Date.now()
    wrapper = mount(ReplayTimeline, {
      props: { agents: AGENTS, nodes: [], events: [],
        timelineStart: new Date(end - 24 * 3600e3).toISOString(), timelineEnd: new Date(end).toISOString() },
      global: { stubs: STUBS },
    })
    await flushPromises()
    expect(spacers().length).toBe(1)
    const spacer = spacers()[0]
    expectPhoneOnlyRoom(spacer)

    const scroller = wrapper.find('.timeline-scroll-container').element
    expect(scroller.contains(spacer.element)).toBe(true)
    const labels = wrapper.findAll('.timeline-scroll-container [data-agent]')
    expect(labels.length).toBeGreaterThan(0)
    const lastLabel = labels[labels.length - 1].element
    // In the column of row labels, after the last one: the row beside it is as
    // tall as that column, so every lane gets the same room.
    expect(spacer.element.parentElement).toBe(lastLabel.parentElement)
    expect(lastLabel.parentElement.lastElementChild).toBe(spacer.element)
  })
})
