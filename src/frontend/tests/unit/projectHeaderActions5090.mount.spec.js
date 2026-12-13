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

import ProjectHeaderActions from '@/components/portal/projects/ProjectHeaderActions.vue'

// A ResizeObserver the test can fire: `resize()` reports a size change to
// every observer, as the browser does when the row's width changes.
const roCallbacks = new Set()
globalThis.ResizeObserver = class {
  constructor(cb) { this.cb = cb }
  observe() { roCallbacks.add(this.cb) }
  unobserve() {}
  disconnect() { roCallbacks.delete(this.cb) }
}
async function resize() {
  for (const cb of [...roCallbacks]) cb([])
  await new Promise((r) => setTimeout(r, 40)) // the row re-measures on the next frame
  await nextTick()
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
    // The open panel's top on screen, when a test sets one (everything else sits at 0).
    const top = this.dataset?.testid === 'project-actions-menu' ? (geo.menuTop ?? 0) : 0
    return { x: 0, y: top, left: 0, top, width: w, height: 34, right: w, bottom: top + 34, toJSON() {} }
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
  roCallbacks.clear()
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

  it('tabbing out of the open menu closes it; moving between the trigger and its items does not', async () => {
    geo.row = 360
    await page(SETS[6][0])
    await openMenu()
    const item = menu().querySelector('button')
    item.dispatchEvent(new FocusEvent('focusout', { bubbles: true, relatedTarget: trigger() }))
    await nextTick()
    expect(menu()).not.toBeNull()
    trigger().dispatchEvent(new FocusEvent('focusout', { bubbles: true, relatedTarget: item }))
    await nextTick()
    expect(menu()).not.toBeNull()
    // Focus going nowhere (the window losing focus, or a click on a menu item
    // in a browser that does not focus buttons on click) is not tabbing out.
    item.dispatchEvent(new FocusEvent('focusout', { bubbles: true, relatedTarget: null }))
    await nextTick()
    expect(menu()).not.toBeNull()
    const outside = row().querySelector('[data-testid="project-start"]')
    item.dispatchEvent(new FocusEvent('focusout', { bubbles: true, relatedTarget: outside }))
    await nextTick()
    expect(menu()).toBeNull()
    await openMenu()
    trigger().dispatchEvent(new FocusEvent('focusout', { bubbles: true, relatedTarget: outside }))
    await nextTick()
    expect(menu()).toBeNull()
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

// ---- focus survives a change of state (principle 5) -----------------------------------
describe('#5090 — focus stays on the control when the project changes under it', () => {
  it('Archive becoming Restore keeps focus on the same button', async () => {
    geo.row = 960
    const p = reactive(project({ milestones: [MILESTONE] }))
    await page(p)
    const btn = row().querySelector('[data-testid="project-archive"]')
    btn.focus()
    p.archived_at = '2026-11-01T00:00:00Z'
    await flushPromises()
    expect(document.activeElement).toBe(btn)
    expect(document.activeElement.dataset.testid).toBe('project-restore')
  })

  it('Restore becoming Archive on a wide row keeps focus on the same button while Mode, Edit and Add milestones come back', async () => {
    geo.row = 900
    const p = reactive(project({ archived_at: '2026-11-01T00:00:00Z' }))
    await page(p)
    expect(trigger()).toBeNull()
    const btn = row().querySelector('[data-testid="project-restore"]')
    btn.focus()
    p.archived_at = null
    await flushPromises()
    await nextTick()
    expect(inRow()).toContain('Add milestones')
    expect(trigger()).toBeNull()
    expect(document.activeElement).toBe(btn)
    expect(btn.isConnected).toBe(true)
    expect(document.activeElement.dataset.testid).toBe('project-archive')
  })

  it('Start project becoming Stop project keeps focus on the same button', async () => {
    geo.row = 960
    const p = reactive(project({ milestones: [MILESTONE] }))
    await page(p)
    const btn = row().querySelector('[data-testid="project-start"]')
    btn.focus()
    p.state = 'running'
    p.status = 'active'
    await flushPromises()
    expect(document.activeElement).toBe(btn)
    expect(document.activeElement.dataset.testid).toBe('project-stop')
  })

  it('Archive chosen from the menu: when the archived set fits and the trigger goes, focus lands on Restore, the last control', async () => {
    geo.row = 360
    const p = reactive(project({ milestones: [MILESTONE] }))
    const w = await page(p)
    // The server answers after the dialog has closed, as it does for real.
    let answer
    projects.setArchived = vi.fn(() => new Promise((resolve) => {
      answer = () => { p.archived_at = '2026-11-01T00:00:00Z'; resolve({}) }
    }))
    await openMenu()
    menu().querySelector('[data-testid="project-archive"]').click()
    await flushPromises()
    const confirm = w.findAllComponents(ConfirmDialog).find((c) => c.props('title') === 'Archive this project?')
    expect(confirm.props('visible')).toBe(true)
    document.querySelector('[data-testid="confirm-dialog-confirm"]').click()
    await flushPromises()
    // The dialog hands focus back to the trigger it was opened from...
    expect(document.activeElement).toBe(trigger())
    expect(projects.setArchived).toHaveBeenCalledWith('prj_1', true)
    answer()
    await flushPromises()
    await nextTick()
    // ...and when the trigger goes, focus goes to the row's last control, Restore.
    expect(trigger()).toBeNull()
    expect(document.activeElement?.dataset?.testid).toBe('project-restore')
  })

  it('a focused trigger that goes away because everything now fits hands focus to the last control in the row', async () => {
    geo.row = 360
    await page(SETS[6][0])
    trigger().focus()
    geo.row = 960
    await resize()
    expect(trigger()).toBeNull()
    expect(document.activeElement?.dataset?.testid).toBe('project-archive')
  })
})

// ---- the menu's own contract, line by line -------------------------------------------
describe('#5090 — the row and its menu', () => {
  it('the row is the positioned box the panel and the mirror hang from', async () => {
    geo.row = 360
    await page(SETS[7][0])
    expect(row().className.split(/\s+/)).toContain('relative')
    await openMenu()
    const cls = menu().className.split(/\s+/)
    for (const c of ['absolute', 'right-0', 'top-full']) expect(cls).toContain(c)
  })

  it('the open panel fits the screen: at most 70% of its height, and never past its bottom edge', async () => {
    const saved = Object.getOwnPropertyDescriptor(window, 'innerHeight')
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: 375 })
    try {
      geo.row = 360
      await page(SETS[7][0])
      // A 667x375 phone held sideways: the panel opens 168px down.
      geo.menuTop = 168
      await openMenu()
      const cls = menu().className.split(/\s+/)
      for (const c of ['max-h-[70vh]', 'overflow-y-auto']) expect(cls).toContain(c)
      // 375 - 168 - 8px clear of the edge = 199px, under 70% of 375 (262.5px).
      expect(menu().style.maxHeight).toBe('199px')
      trigger().click()
      await nextTick()
      // Opened high on a tall screen, 70% of the height is the tighter limit.
      Object.defineProperty(window, 'innerHeight', { configurable: true, value: 900 })
      geo.menuTop = 20
      await openMenu()
      expect(menu().style.maxHeight).toBe('630px')
      trigger().click()
      await nextTick()
      // Opened almost at the bottom, it keeps room for two items rather than collapsing.
      geo.menuTop = 880
      await openMenu()
      expect(menu().style.maxHeight).toBe('96px')
    } finally {
      delete geo.menuTop
      if (saved) Object.defineProperty(window, 'innerHeight', saved)
      else delete window.innerHeight
    }
  })

  it('the trigger is named for what it holds: "N more actions"', async () => {
    geo.row = 360
    await page(SETS[7][0])
    expect(trigger().getAttribute('aria-label')).toBe('5 more actions')
  })

  it('a press inside the row or menu leaves the menu open; outside closes it', async () => {
    geo.row = 360
    await page(SETS[7][0])
    await openMenu()
    menu().querySelector('button').dispatchEvent(new Event('pointerdown', { bubbles: true }))
    trigger().dispatchEvent(new Event('pointerdown', { bubbles: true }))
    await nextTick()
    expect(menu()).not.toBeNull()
    document.body.dispatchEvent(new Event('pointerdown', { bubbles: true }))
    await nextTick()
    expect(menu()).toBeNull()
  })

  it('Escape that closes the menu is consumed, so it does not also close what is around it', async () => {
    geo.row = 360
    await page(SETS[7][0])
    await openMenu()
    const ev = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true })
    menu().querySelector('button').dispatchEvent(ev)
    expect(ev.defaultPrevented).toBe(true)
  })

  it('the row re-fits when its width changes', async () => {
    geo.row = 960
    await page(SETS[7][0])
    expect(trigger()).toBeNull()
    geo.row = 360
    await resize()
    expect(trigger().textContent.trim()).toBe('5 more')
    expect(drawnWidth()).toBeLessThanOrEqual(360)
  })

  it('a menu open when the window drops below 640px is closed, and does not reopen by itself above it', async () => {
    geo.row = 360
    await page(SETS[7][0])
    await openMenu()
    geo.wide = false
    await resize()
    expect(menu()).toBeNull()
    geo.wide = true
    await resize()
    expect(trigger()).not.toBeNull()
    expect(menu()).toBeNull()
    expect(trigger().getAttribute('aria-expanded')).toBe('false')
  })

  it('a menu open when everything comes to fit is closed, and does not reopen when the row narrows again', async () => {
    geo.row = 360
    await page(SETS[7][0])
    await openMenu()
    geo.row = 960
    await resize()
    expect(trigger()).toBeNull()
    geo.row = 360
    await resize()
    expect(menu()).toBeNull()
    expect(trigger().getAttribute('aria-expanded')).toBe('false')
  })

  it('a tiny row puts every movable action in the menu rather than all of them in the row', async () => {
    geo.row = 120
    await page(SETS[7][0])
    expect(inRow()).toEqual(['Start project'])
    expect(trigger().textContent.trim()).toBe('6 more')
  })
})

// ---- the component on its own: widths it cannot get from the project page -----------
function bare(actions) {
  return mount(ProjectHeaderActions, { props: { actions }, attrs: { 'data-testid': 'project-actions' }, attachTo: document.body })
}
const act = (id, label, extra = {}) => ({ id, label, variant: 'ghost', testid: `a-${id}`, run: vi.fn(), ...extra })

describe('#5090 — ProjectHeaderActions on its own', () => {
  it('measures the widest trigger it can need, so a two-digit count never overflows', async () => {
    const actions = Array.from({ length: 11 }, (_, i) => act(`x${i}`, `Act ${i + 1}`))
    for (let width = 90; width <= 900; width += 13) {
      document.body.innerHTML = ''
      geo.row = width
      bare(actions)
      await flushPromises()
      expect(drawnWidth(), `row ${width}px`).toBeLessThanOrEqual(width)
    }
  })

  it('a person with no actions gets no fixed-height row; one action is enough for it', async () => {
    bare([])
    await flushPromises()
    expect(row().className.split(/\s+/)).not.toContain('sm:h-11')
    document.body.innerHTML = ''
    bare([act('x', 'Members & access')])
    await flushPromises()
    expect(row().className.split(/\s+/)).toContain('sm:h-11')
  })

  it('unmounting with the menu open removes its outside-press listener', async () => {
    geo.row = 120
    const add = vi.spyOn(document, 'addEventListener')
    const remove = vi.spyOn(document, 'removeEventListener')
    try {
      const w = bare([act('a', 'Mark done'), act('b', 'Members & access'), act('c', 'Archive')])
      await flushPromises()
      await openMenu()
      expect(menu()).not.toBeNull()
      const handler = add.mock.calls.find(([type]) => type === 'pointerdown')?.[1]
      expect(handler).toBeTypeOf('function')
      remove.mockClear()
      w.unmount()
      expect(remove.mock.calls.some(([type, fn]) => type === 'pointerdown' && fn === handler)).toBe(true)
    } finally {
      add.mockRestore()
      remove.mockRestore()
    }
  })

  it('actions added while a row button is focused: that button stays drawn in place and keeps focus', async () => {
    geo.row = 900
    const w = bare([act('a', 'Mark done'), act('c', 'Archive')])
    await flushPromises()
    const btn = row().querySelector('[data-testid="a-c"]')
    btn.focus()
    await w.setProps({ actions: [act('a', 'Mark done'), act('n1', 'Edit'), act('n2', 'Add milestones'), act('c', 'Archive')] })
    await flushPromises()
    expect(btn.isConnected).toBe(true)
    expect(document.activeElement).toBe(btn)
  })

  it('an action added ahead of a focused row button, in a row with a menu: the button still fits, so it stays drawn and keeps focus', async () => {
    geo.row = 330
    const w = bare([act('a', 'Mark done'), act('b', 'Edit'), act('c', 'Members & access'), act('d', 'Archive')])
    await flushPromises()
    expect(trigger().textContent.trim()).toBe('2 more')
    const btn = row().querySelector(':scope > [data-testid="a-b"]')
    btn.focus()
    await w.setProps({ actions: [act('n', 'Go'), act('a', 'Mark done'), act('b', 'Edit'), act('c', 'Members & access'), act('d', 'Archive')] })
    await flushPromises()
    expect(trigger().textContent.trim()).toBe('2 more')
    expect(btn.isConnected).toBe(true)
    expect(document.activeElement).toBe(btn)
  })

  it('re-fits when a pinned action starts its spinner and its label grows', async () => {
    geo.row = 340
    const actions = reactive([
      act('go', 'Go', { pinned: true, loading: false, loadingLabel: 'Working on it, please wait' }),
      act('a', 'Alpha'), act('b', 'Beta'), act('c', 'Gamma'),
    ])
    bare(actions)
    await flushPromises()
    expect(trigger()).toBeNull()
    actions[0].loading = true
    await flushPromises()
    expect(drawnWidth()).toBeLessThanOrEqual(340)
    expect(trigger().textContent.trim()).toBe('3 more')
  })

  it('re-fits when only a label grows, with nothing else about the actions changing', async () => {
    geo.row = 300
    const actions = reactive([act('a', 'Alpha'), act('b', 'Beta'), act('c', 'Gamma'), act('d', 'Delta')])
    bare(actions)
    await flushPromises()
    expect(trigger()).toBeNull()
    actions[3].label = 'Delta, a much longer label'
    await flushPromises()
    expect(drawnWidth()).toBeLessThanOrEqual(300)
    expect(trigger().textContent.trim()).toBe('1 more')
  })

  it('re-fits once the web fonts have loaded (text widths change, the row does not)', async () => {
    let fontsLoaded
    Object.defineProperty(document, 'fonts', { configurable: true, value: { ready: new Promise((r) => { fontsLoaded = r }) } })
    try {
      geo.row = 960
      bare([act('a', 'Alpha'), act('b', 'Beta'), act('c', 'Gamma'), act('d', 'Delta')])
      await flushPromises()
      expect(trigger()).toBeNull()
      geo.row = 200 // what the swapped font now needs, with no resize event
      fontsLoaded()
      await flushPromises()
      expect(trigger()).not.toBeNull()
      expect(drawnWidth()).toBeLessThanOrEqual(200)
    } finally {
      delete document.fonts
    }
  })

  it('an action chosen from the menu runs with focus already back on the trigger', async () => {
    geo.row = 200
    let focusedWhenRun = null
    const run = vi.fn(() => { focusedWhenRun = document.activeElement })
    bare([act('a', 'Alpha'), act('b', 'Beta'), act('c', 'Gamma', { run }), act('d', 'Delta')])
    await flushPromises()
    await openMenu()
    menu().querySelector('[data-testid="a-c"]').click()
    expect(run).toHaveBeenCalledTimes(1)
    expect(focusedWhenRun).toBe(trigger())
  })
})

// ---- ProjectPage: what the row offers, and how the primary behaves --------------------
describe('#5090 — the project page keeps every gate and look it had', () => {
  // The look BaseButton gives each variant: primary is the filled action colour,
  // secondary the bordered white/gray-800 button.
  const looks = (id) => {
    const cls = row().querySelector(`[data-testid="${id}"]`).className.split(/\s+/)
    if (cls.includes('bg-action-primary-600')) return 'primary'
    if (cls.includes('border-gray-300') && cls.includes('bg-white')) return 'secondary'
    if (cls.includes('border-transparent') && cls.includes('bg-transparent') && cls.includes('text-action-primary-600')) return 'ghost'
    return 'other'
  }

  it('every button in the row keeps the look it had: Members & access secondary, the other movable actions ghost', async () => {
    geo.row = 960
    await page(SETS[7][0])
    expect(trigger()).toBeNull()
    const seen = Object.fromEntries(['project-start', 'project-mark-done', 'project-edit', 'project-milestones-start', 'project-members-open', 'project-archive']
      .map((id) => [id, looks(id)]))
    expect(seen).toEqual({
      'project-start': 'primary',
      'project-mark-done': 'ghost',
      'project-edit': 'ghost',
      'project-milestones-start': 'ghost',
      'project-members-open': 'secondary',
      'project-archive': 'ghost',
    })
  })

  it('the row sits above the name from sm up', async () => {
    await page(SETS[7][0])
    expect(row().className.split(/\s+/)).toContain('sm:order-first')
  })

  it('Start project is the primary look; Stop project is the secondary look', async () => {
    geo.row = 960
    const p = reactive(project({ milestones: [MILESTONE] }))
    await page(p)
    expect(looks('project-start')).toBe('primary')
    p.state = 'running'
    p.status = 'active'
    await flushPromises()
    expect(looks('project-stop')).toBe('secondary')
  })

  it('Start project shows its spinner and "Starting…" while the start is under way', async () => {
    geo.row = 960
    await page(project({ milestones: [MILESTONE] }))
    projects.startProject = vi.fn(() => new Promise(() => {}))
    row().querySelector('[data-testid="project-start"]').click()
    await flushPromises()
    const b = row().querySelector('[data-testid="project-start"]')
    expect(b.getAttribute('aria-busy')).toBe('true')
    expect(b.textContent.trim()).toBe('Starting…')
    expect(b.disabled).toBe(true)
  })

  it('Stop project asks first, then shows its spinner and "Stopping…"', async () => {
    geo.row = 960
    await page(project({ state: 'running', status: 'active', milestones: [MILESTONE] }))
    projects.stopProject = vi.fn(() => new Promise(() => {}))
    row().querySelector('[data-testid="project-stop"]').click()
    await flushPromises()
    expect(projects.stopProject).not.toHaveBeenCalled()
    document.querySelector('[data-testid="confirm-dialog-confirm"]').click()
    await flushPromises()
    const b = row().querySelector('[data-testid="project-stop"]')
    expect(b.getAttribute('aria-busy')).toBe('true')
    expect(b.textContent.trim()).toBe('Stopping…')
  })

  it('an archived project offers neither Edit nor Add milestones, even to an editor', async () => {
    geo.row = 960
    await page(project({ archived_at: '2026-11-01T00:00:00Z' }))
    expect(inRow()).toEqual(['Members & access', 'Restore'])
    expect(document.querySelector('[data-testid="project-edit"]')).toBeNull()
    expect(document.querySelector('[data-testid="project-milestones-start"]')).toBeNull()
  })

  it('a guest is offered neither Add milestones nor Members & access, even with edit rights', async () => {
    geo.row = 960
    await page(project({ guest: true, can: { edit: true, archive: false } }))
    expect(document.querySelector('[data-testid="project-milestones-start"]')).toBeNull()
    expect(document.querySelector('[data-testid="project-members-open"]')).toBeNull()
    expect(document.querySelector('[data-testid="project-edit"]')).not.toBeNull()
  })
})

// ---- focus when the row re-fits around it ------------------------------------------
describe('#5090 — focus when a re-fit moves the control that holds it', () => {
  it('focus outside the row stays where it is when the trigger goes', async () => {
    geo.row = 360
    await page(SETS[6][0])
    const input = document.createElement('input')
    document.body.appendChild(input)
    input.focus()
    geo.row = 960
    await resize()
    expect(trigger()).toBeNull()
    expect(document.activeElement).toBe(input)
  })

  it('a focused trigger that is still needed keeps focus when the row narrows further', async () => {
    geo.row = 576
    await page(SETS[7][0])
    trigger().focus()
    geo.row = 360
    await resize()
    expect(trigger().textContent.trim()).toBe('5 more')
    expect(document.activeElement).toBe(trigger())
  })

  it('focus on an item in the open menu stays there when the row narrows and the trigger is still needed', async () => {
    geo.row = 576
    await page(SETS[6][0])
    await openMenu()
    const item = menu().querySelector('[data-testid="project-members-open"]')
    item.focus()
    geo.row = 360
    await resize()
    expect(trigger().textContent.trim()).toBe('4 more')
    expect(document.activeElement).toBe(item)
  })

  it('focus on an item in the open menu follows it into the row when everything comes to fit', async () => {
    geo.row = 360
    await page(SETS[6][0])
    await openMenu()
    menu().querySelector('[data-testid="project-edit"]').focus()
    geo.row = 960
    await resize()
    expect(menu()).toBeNull()
    expect(document.activeElement).toBe(row().querySelector(':scope > [data-testid="project-edit"]'))
  })

  it('focus on the Mode select in the open menu follows it into the row when everything comes to fit', async () => {
    geo.row = 300
    await page(SETS[6][0])
    await openMenu()
    menu().querySelector('select').focus()
    expect(document.activeElement.tagName).toBe('SELECT')
    geo.row = 960
    await resize()
    expect(menu()).toBeNull()
    expect(document.activeElement).toBe(row().querySelector(':scope > [data-action-slot="mode"] select'))
  })

  it('focus back on the trigger after choosing an item follows that action into the row when everything comes to fit', async () => {
    geo.row = 200
    bare([act('a', 'Alpha'), act('b', 'Beta'), act('c', 'Gamma'), act('d', 'Delta')])
    await flushPromises()
    expect(trigger().textContent.trim()).toBe('3 more')
    await openMenu()
    menu().querySelector('[data-testid="a-b"]').click()
    await nextTick()
    expect(document.activeElement).toBe(trigger())
    geo.row = 900
    await resize()
    expect(trigger()).toBeNull()
    // Beta, the action used, not Delta, the row's last control.
    expect(document.activeElement).toBe(row().querySelector(':scope > [data-testid="a-b"]'))
  })

  it('focus on the trigger after choosing an item stays there while the trigger is still needed, even when that action comes back into the row', async () => {
    geo.row = 200
    bare([act('a', 'Alpha'), act('b', 'Beta'), act('c', 'Gamma'), act('d', 'Delta')])
    await flushPromises()
    await openMenu()
    menu().querySelector('[data-testid="a-b"]').click()
    await nextTick()
    geo.row = 260
    await resize()
    expect(row().querySelector(':scope > [data-testid="a-b"]')).not.toBeNull()
    expect(trigger().textContent.trim()).toBe('2 more')
    expect(document.activeElement).toBe(trigger())
  })

  it('reopening the menu forgets the item chosen before: with nothing chosen since, the vanishing trigger hands focus to the last control', async () => {
    geo.row = 200
    bare([act('a', 'Alpha'), act('b', 'Beta'), act('c', 'Gamma'), act('d', 'Delta')])
    await flushPromises()
    await openMenu()
    menu().querySelector('[data-testid="a-b"]').click()
    await nextTick()
    await openMenu()
    document.activeElement.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await nextTick()
    expect(document.activeElement).toBe(trigger())
    geo.row = 900
    await resize()
    expect(trigger()).toBeNull()
    expect(document.activeElement).toBe(row().querySelector(':scope > [data-testid="a-d"]'))
  })

  it('a focused Mode select that moves into the menu hands focus to the trigger now in front of it', async () => {
    geo.row = 576
    await page(SETS[6][0])
    row().querySelector('select').focus()
    geo.row = 300
    await resize()
    expect(row().querySelector(':scope > div > select, :scope > div select')).toBeNull()
    expect(document.activeElement).toBe(trigger())
  })

  it('a focused button that moves into the menu hands focus to the trigger', async () => {
    geo.row = 960
    await page(SETS[6][0])
    row().querySelector('[data-testid="project-edit"]').focus()
    geo.row = 360
    await resize()
    expect(row().querySelector(':scope > [data-testid="project-edit"]')).toBeNull()
    expect(document.activeElement).toBe(trigger())
  })

  it('focus on an item in the open menu follows it back into the row when the row widens and the trigger is still needed', async () => {
    geo.row = 360
    await page(SETS[6][0])
    await openMenu()
    menu().querySelector('[data-testid="project-edit"]').focus()
    geo.row = 576
    await resize()
    expect(trigger().textContent.trim()).toBe('2 more')
    const edit = row().querySelector(':scope > [data-testid="project-edit"]')
    expect(edit).not.toBeNull()
    expect(document.activeElement).toBe(edit)
  })

  it('focus on the Mode select in the open menu follows it back into the row when the trigger is still needed', async () => {
    geo.row = 300
    await page(SETS[6][0])
    await openMenu()
    menu().querySelector('select').focus()
    geo.row = 360
    await resize()
    expect(trigger().textContent.trim()).toBe('4 more')
    const select = row().querySelector(':scope > [data-action-slot="mode"] select')
    expect(select).not.toBeNull()
    expect(document.activeElement).toBe(select)
  })

  it('a focused button that stays in the row keeps focus when the row narrows', async () => {
    geo.row = 960
    await page(SETS[6][0])
    const start = row().querySelector('[data-testid="project-start"]')
    start.focus()
    geo.row = 360
    await resize()
    expect(document.activeElement).toBe(start)
  })
})
