// @vitest-environment jsdom
/**
 * #5090 — the project page's action row stays ONE row from `sm` (640px) up.
 *
 * Since #4597 the actions sit in their own row above the project name. That
 * row wrapped (`flex-wrap`, no overflow menu), so between 640 and 1024px it
 * took two or three lines and pushed the name down by 42 or 84px, and the
 * name's position also changed with how many actions a person had (three to
 * seven, by state and permissions). Principles 10 and 30: a single row with a
 * counted overflow menu, so the content below starts at the same y for any
 * number of actions.
 *
 * jsdom has no layout engine, so geometry is supplied: every element is as
 * wide as its text (a select is a fixed 130px), and the action row is as wide
 * as the test says. What is checked is what a person sees — which actions are
 * in the row, that the row plus its trigger fits the width (so it cannot take
 * a second line), what the trigger says, that each hidden action is in the
 * menu and still does what its button did, and the keyboard contract.
 */
import { describe, it, expect, beforeAll, afterAll, beforeEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { nextTick, reactive } from 'vue'
import { setActivePinia, createPinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'

vi.mock('@/stores/auth', () => ({
  useAuthStore: () => ({ isAuthenticated: true, authHeader: {}, logout: vi.fn() }),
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

import { useClientPortalStore } from '@/stores/clientPortal'
import { useProjectsStore } from '@/stores/projects'
import ProjectPage from '@/components/portal/projects/ProjectPage.vue'
import ProjectMembersModal from '@/components/portal/projects/ProjectMembersModal.vue'
import ProjectCreateModal from '@/components/portal/projects/ProjectCreateModal.vue'
import ProjectMilestoneModal from '@/components/portal/projects/ProjectMilestoneModal.vue'
import ConfirmDialog from '@/components/ConfirmDialog.vue'

globalThis.ResizeObserver = globalThis.ResizeObserver || class {
  observe() {}
  unobserve() {}
  disconnect() {}
}

// ---- supplied geometry --------------------------------------------------------------
const GAP = 8
const SELECT_W = 130
const geo = { row: 576, wide: true } // 576 = a 640px window minus the page's 2×32 padding
const ROW_SEL = '[data-testid="project-actions"]'
const isRow = (el) => el?.dataset?.testid === 'project-actions'
function widthOf(el) {
  if (el.tagName === 'SELECT' || el.querySelector?.('select')) return SELECT_W
  return Math.round((el.textContent || '').replace(/\s+/g, ' ').trim().length * 7.5 + 30)
}
const saved = {}
beforeAll(() => {
  saved.rect = Element.prototype.getBoundingClientRect
  saved.cw = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientWidth')
  saved.gcs = window.getComputedStyle
  saved.mm = window.matchMedia
  Element.prototype.getBoundingClientRect = function rect() {
    const w = isRow(this) ? geo.row : widthOf(this)
    return { x: 0, y: 0, left: 0, top: 0, width: w, height: 34, right: w, bottom: 34, toJSON() {} }
  }
  Object.defineProperty(HTMLElement.prototype, 'clientWidth', {
    configurable: true,
    get() { return isRow(this) ? geo.row : 0 },
  })
  window.getComputedStyle = (el, pseudo) => {
    const s = saved.gcs.call(window, el, pseudo)
    if (!isRow(el)) return s
    return new Proxy(s, {
      get(t, k) {
        if (k === 'columnGap' || k === 'gap') return `${GAP}px`
        const v = Reflect.get(t, k)
        return typeof v === 'function' ? v.bind(t) : v
      },
    })
  }
  window.matchMedia = (q) => ({
    matches: /min-width:\s*640px/.test(q) ? geo.wide : false,
    media: q, onchange: null,
    addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {}, dispatchEvent() { return false },
  })
})
afterAll(() => {
  Element.prototype.getBoundingClientRect = saved.rect
  if (saved.cw) Object.defineProperty(HTMLElement.prototype, 'clientWidth', saved.cw)
  window.getComputedStyle = saved.gcs
  window.matchMedia = saved.mm
})

// ---- the project, in the shapes that give 3 to 7 actions ------------------------------
const ME = 'eva@example.com'
const MILESTONE = { id: 'ms_1', title: 'Beta', position: 0, status: 'open' }
function project(over = {}) {
  return {
    id: 'prj_1', name: 'Q4 launch', goal: 'Ship it.', status: 'not_started', state: 'not_started', mode: 'track',
    status_by: null, status_at: null, visibility: 'members',
    created_by: ME, updated_at: '2026-11-12T08:00:00Z', archived_at: null,
    steward: { kind: 'person', ref: ME },
    members: [{ email: ME, role: 'creator' }],
    agents: [{ agent_name: 'scout', state: 'active' }],
    my_chats: [], rooms: [], others_chat_count: 0, milestones: [],
    can: { manage_members: true, manage_agents: true, edit: true, archive: true, work: true, contribute: true, set_health: true },
    rollup: { by_status: {}, awaiting_verification: [], stuck: [], stale: [], health: null, health_due: false, last_activity_at: null },
    metrics: [], asks: { mine: [], others_open: 0 },
    ...over,
  }
}
// Each case: the project, and every action it offers in row order ('Mode' = the select).
const SETS = {
  7: [project(), ['Start project', 'Mark done', 'Mode', 'Edit', 'Add milestones', 'Members & access', 'Archive']],
  6: [project({ milestones: [MILESTONE] }), ['Start project', 'Mark done', 'Mode', 'Edit', 'Members & access', 'Archive']],
  5: [project({ status: 'done', state: 'done', milestones: [MILESTONE] }), ['Reopen project', 'Mode', 'Edit', 'Members & access', 'Archive']],
  4: [project({ mode: 'turbo', milestones: [MILESTONE] }), ['Mode', 'Edit', 'Members & access', 'Archive']],
  3: [project({ mode: 'turbo', milestones: [MILESTONE], can: { edit: true, archive: false, contribute: true } }), ['Mode', 'Edit', 'Members & access']],
}
// The primary verb never leaves the row; the Mode select leaves it last.
const PINNED = new Set(['Start project', 'Reopen project', 'Stop project'])
const packOrder = (all) => [...all.filter((a) => a === 'Mode'), ...all.filter((a) => a !== 'Mode' && !PINNED.has(a))]

let projects
let router
async function page(p) {
  projects.fetchProject = vi.fn()
  projects.pageState = vi.fn(() => ({ data: p, loaded: true, loading: false, error: null, notFound: false }))
  projects.startProject = vi.fn().mockResolvedValue({})
  projects.stopProject = vi.fn().mockResolvedValue({})
  projects.setMode = vi.fn().mockResolvedValue({})
  projects.update = vi.fn().mockResolvedValue({})
  projects.setArchived = vi.fn().mockResolvedValue({})
  projects.fetchRunsWaiting = vi.fn().mockResolvedValue([])
  const w = mount(ProjectPage, {
    props: { projectId: 'prj_1', myEmail: ME },
    global: {
      plugins: [router],
      stubs: { ProjectMembersModal: true, ProjectCreateModal: true, ProjectMilestoneModal: true },
    },
    attachTo: document.body,
  })
  await flushPromises()
  await nextTick()
  return w
}

const row = () => document.querySelector(ROW_SEL)
const trigger = () => row().querySelector('[data-testid="project-actions-more"]')
const menu = () => document.querySelector('[data-testid="project-actions-menu"]')
// What is drawn IN the row: its laid-out children, not the menu nor anything aria-hidden.
function rowItems() {
  return [...row().children].filter((el) => el.getAttribute('aria-hidden') !== 'true'
    && el.dataset.testid !== 'project-actions-menu' && el.style.position !== 'absolute')
}
const labelOf = (el) => (el.querySelector?.('select') || el.tagName === 'SELECT' ? 'Mode' : el.textContent.replace(/\s+/g, ' ').trim())
const inRow = () => rowItems().filter((el) => el !== trigger()).map(labelOf)
const menuLabels = () => [...menu().children].map(labelOf)
const drawnWidth = () => {
  const items = rowItems()
  return items.reduce((s, el) => s + widthOf(el), 0) + GAP * Math.max(0, items.length - 1)
}
async function openMenu() {
  trigger().click()
  await nextTick()
  await nextTick()
}

beforeEach(async () => {
  document.body.innerHTML = ''
  localStorage.clear()
  setActivePinia(createPinia())
  vi.clearAllMocks()
  geo.row = 576
  geo.wide = true
  const portal = useClientPortalStore()
  projects = useProjectsStore()
  portal.fetchAsks = vi.fn()
  portal.asksLoaded = true
  portal.agents = [{ name: 'scout' }]
  router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:p(.*)*', component: { template: '<div/>' } }] })
  await router.push('/workspace/projects/prj_1')
  await router.isReady()
})

describe('#5090 — one action row from 640px up, with a counted overflow menu', () => {
  for (const n of [7, 6, 5, 4, 3]) {
    for (const width of [576, 360, 260]) {
      it(`${n} actions in a ${width}px row: the row fits on one line and every action is in the row or the menu`, async () => {
        geo.row = width
        const [p, all] = SETS[n]
        await page(p)
        expect(all).toHaveLength(n)
        // The drawn row never needs a second line.
        expect(drawnWidth()).toBeLessThanOrEqual(width)
        const shown = inRow()
        const hidden = all.filter((a) => !shown.includes(a))
        // The primary action always stays in the row.
        for (const a of all.filter((x) => PINNED.has(x))) expect(shown).toContain(a)
        // Which actions hide is deterministic: the last ones of the row's order,
        // the Mode select only after every other.
        const order = packOrder(all)
        expect(new Set(hidden)).toEqual(new Set(order.slice(order.length - hidden.length)))
        // Row order is unchanged for what stays.
        expect(shown).toEqual(all.filter((a) => shown.includes(a)))
        if (hidden.length) {
          // The trigger says how many it holds, and the menu holds exactly those.
          expect(trigger().textContent.replace(/\s+/g, ' ').trim()).toBe(`${hidden.length} more`)
          expect(trigger().getAttribute('aria-expanded')).toBe('false')
          await openMenu()
          // ...in the row's order.
          expect(menuLabels()).toEqual(hidden)
        } else {
          expect(trigger()).toBeNull()
        }
      })
    }
  }

  it('the seven-action row at 640px keeps Start, Mark done, Mode and Edit and counts the other three', async () => {
    await page(SETS[7][0])
    expect(inRow()).toEqual(['Start project', 'Mark done', 'Mode', 'Edit'])
    expect(trigger().textContent.trim()).toBe('3 more')
  })

  it('a row wide enough for everything has no trigger and no menu (1440px today)', async () => {
    geo.row = 960
    await page(SETS[7][0])
    expect(inRow()).toEqual(SETS[7][1])
    expect(trigger()).toBeNull()
  })

  it('the row cannot wrap, its labels cannot break, and it has one fixed height from sm up', async () => {
    await page(SETS[3][0])
    const cls = row().className.split(/\s+/)
    expect(cls).toContain('sm:flex-nowrap')
    expect(cls).toContain('sm:h-11')
    // ...and no label breaks onto a second line inside its button.
    expect(cls).toContain('sm:whitespace-nowrap')
  })

  it('below 640px nothing changes: every action stays in the wrapping row and no menu exists', async () => {
    geo.wide = false
    geo.row = 300
    await page(SETS[7][0])
    expect(inRow()).toEqual(SETS[7][1])
    expect(trigger()).toBeNull()
    expect(row().className.split(/\s+/)).toContain('flex-wrap')
  })
})

describe('#5090 — a hidden action does from the menu exactly what its button did', () => {
  // 360px: Start + Mode + the trigger fill the row, so all five movable actions are in the menu.
  beforeEach(() => { geo.row = 360 })

  it('all five movable actions are in the menu at 360px', async () => {
    await page(SETS[7][0])
    expect(inRow()).toEqual(['Start project', 'Mode'])
    await openMenu()
    expect(menuLabels()).toEqual(['Mark done', 'Edit', 'Add milestones', 'Members & access', 'Archive'])
  })

  it('Mark done marks the project done', async () => {
    await page(SETS[7][0])
    await openMenu()
    menu().querySelector('[data-testid="project-mark-done"]').click()
    await flushPromises()
    expect(projects.update).toHaveBeenCalledWith('prj_1', { status: 'done' })
    expect(menu()).toBeNull()
  })

  it('Edit opens the edit dialog', async () => {
    const w = await page(SETS[7][0])
    expect(w.findComponent(ProjectCreateModal).props('modelValue')).toBe(false)
    await openMenu()
    menu().querySelector('[data-testid="project-edit"]').click()
    await flushPromises()
    expect(w.findComponent(ProjectCreateModal).props('modelValue')).toBe(true)
  })

  it('Add milestones opens the milestone dialog for a new milestone', async () => {
    const w = await page(SETS[7][0])
    await openMenu()
    menu().querySelector('[data-testid="project-milestones-start"]').click()
    await flushPromises()
    expect(w.findComponent(ProjectMilestoneModal).props('modelValue')).toBe(true)
    expect(w.findComponent(ProjectMilestoneModal).props('milestone')).toBeNull()
  })

  it('Members & access opens the members dialog', async () => {
    const w = await page(SETS[7][0])
    await openMenu()
    menu().querySelector('[data-testid="project-members-open"]').click()
    await flushPromises()
    expect(w.findComponent(ProjectMembersModal).props('modelValue')).toBe(true)
  })

  it('Archive still asks first and archives only on confirm', async () => {
    const w = await page(SETS[7][0])
    await openMenu()
    menu().querySelector('[data-testid="project-archive"]').click()
    await flushPromises()
    const confirm = w.findAllComponents(ConfirmDialog).find((c) => c.props('title') === 'Archive this project?')
    expect(confirm.props('visible')).toBe(true)
    expect(projects.setArchived).not.toHaveBeenCalled()
    confirm.vm.$emit('confirm')
    await flushPromises()
    expect(projects.setArchived).toHaveBeenCalledWith('prj_1', true)
  })

  it('Restore on an archived project restores it', async () => {
    geo.row = 200
    await page(project({ archived_at: '2026-11-01T00:00:00Z', milestones: [MILESTONE] }))
    await openMenu()
    expect(menuLabels()).toContain('Restore')
    menu().querySelector('[data-testid="project-restore"]').click()
    await flushPromises()
    expect(projects.setArchived).toHaveBeenCalledWith('prj_1', false)
  })

  it('the primary action stays a button in the row with its own handler', async () => {
    await page(SETS[7][0])
    row().querySelector('[data-testid="project-start"]').click()
    await flushPromises()
    expect(projects.startProject).toHaveBeenCalledWith('prj_1')
  })
})

describe('#5090 — keyboard', () => {
  beforeEach(() => { geo.row = 360 })

  it('opening moves focus to the first item; Escape closes and returns focus to the trigger', async () => {
    await page(SETS[7][0])
    const t = trigger()
    t.focus()
    await openMenu()
    expect(t.getAttribute('aria-expanded')).toBe('true')
    expect(t.getAttribute('aria-controls')).toBe(menu().id)
    const first = menu().querySelector('button')
    expect(document.activeElement).toBe(first)
    first.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await nextTick()
    expect(menu()).toBeNull()
    expect(document.activeElement).toBe(trigger())
    expect(trigger().getAttribute('aria-expanded')).toBe('false')
  })

  it('Escape on the trigger closes the open menu too', async () => {
    await page(SETS[7][0])
    await openMenu()
    trigger().dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await nextTick()
    expect(menu()).toBeNull()
    expect(document.activeElement).toBe(trigger())
  })

  it('the menu items are plain buttons in tab order straight after the trigger', async () => {
    await page(SETS[7][0])
    await openMenu()
    const t = trigger()
    const items = [...menu().querySelectorAll('button')]
    expect(items).toHaveLength(5)
    for (const b of items) {
      expect(b.getAttribute('tabindex')).not.toBe('-1')
      expect(b.disabled).toBe(false)
    }
    // Nothing focusable sits between the trigger and the first item.
    const focusables = [...document.querySelectorAll('button, select, a[href], input, [tabindex]:not([tabindex="-1"])')]
      .filter((el) => !el.closest('[aria-hidden="true"]'))
    expect(focusables[focusables.indexOf(t) + 1]).toBe(items[0])
  })

  it('choosing an item closes the menu and puts focus back on the trigger', async () => {
    await page(SETS[7][0])
    await openMenu()
    menu().querySelector('[data-testid="project-edit"]').click()
    await nextTick()
    expect(menu()).toBeNull()
    expect(document.activeElement).toBe(trigger())
  })

  it('a pointer press outside the row closes the menu', async () => {
    await page(SETS[7][0])
    await openMenu()
    document.body.dispatchEvent(new Event('pointerdown', { bubbles: true }))
    await nextTick()
    expect(menu()).toBeNull()
  })
})

describe('#5090 — the Mode select leaves the row last, and works the same in the menu', () => {
  it('stays in the row while it fits beside the primary action and the trigger', async () => {
    geo.row = 360
    await page(SETS[7][0])
    expect(inRow()).toContain('Mode')
  })

  it('is not kept on a row half a pixel too short for it', async () => {
    // 348px: Start (127.5) + Mode (130) + the trigger (75) + two gaps = 348.5.
    geo.row = 348
    await page(SETS[7][0])
    expect(drawnWidth()).toBeLessThanOrEqual(348)
    expect(inRow()).toEqual(['Start project'])
  })

  it('moves to the menu only when it does not fit, and still sets the mode', async () => {
    // 300px: Start (127.5) + the trigger (75) + a gap leave 89.5px, less than the select's 130.
    geo.row = 300
    await page(SETS[7][0])
    expect(inRow()).toEqual(['Start project'])
    expect(drawnWidth()).toBeLessThanOrEqual(300)
    expect(trigger().textContent.trim()).toBe('6 more')
    // Exactly one Mode select on the page, wherever it is drawn.
    expect(document.querySelectorAll('#project-mode')).toHaveLength(0)
    await openMenu()
    expect(menuLabels()).toEqual(['Mark done', 'Mode', 'Edit', 'Add milestones', 'Members & access', 'Archive'])
    const sel = menu().querySelector('select')
    expect(document.querySelectorAll('#project-mode')).toHaveLength(1)
    expect([...sel.options].map((o) => o.text)).toEqual(['Mode: Track', 'Mode: Propose', 'Mode: Auto'])
    sel.value = 'auto'
    sel.dispatchEvent(new Event('change'))
    await flushPromises()
    expect(projects.setMode).toHaveBeenCalledWith('prj_1', 'auto')
  })

  it('a select that appears while the row is full is measured, not left in the menu', async () => {
    // Archived: Members & access and Restore only, both in the menu at 100px.
    const p = reactive(project({ archived_at: '2026-11-01T00:00:00Z', milestones: [MILESTONE] }))
    geo.row = 100
    await page(p)
    expect(inRow()).toEqual([])
    // Restored, on a wider row: the Mode select arrives and fits beside Start and the trigger.
    geo.row = 360
    p.archived_at = null
    await flushPromises()
    await nextTick()
    expect(inRow()).toEqual(['Start project', 'Mode'])
    expect(drawnWidth()).toBeLessThanOrEqual(360)
  })

  it('in the menu it is reachable by keyboard, and Escape from it closes the menu onto the trigger', async () => {
    geo.row = 300
    await page(project({ milestones: [MILESTONE], status: 'done', state: 'done' }))
    // Reopen project, then Mode, Edit, Members & access, Archive in the menu.
    expect(inRow()).toEqual(['Reopen project'])
    await openMenu()
    const sel = menu().querySelector('select')
    // The select is the first control in the menu, so it takes the focus.
    expect(document.activeElement).toBe(sel)
    sel.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await nextTick()
    expect(menu()).toBeNull()
    expect(document.activeElement).toBe(trigger())
  })
})
