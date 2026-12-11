// @vitest-environment jsdom
/**
 * #5069 — one agent, one avatar tile everywhere (#4518). #4569 moved the
 * header and the sidebar agent row onto the display label; the other Workspace
 * surfaces that draw an agent's tile kept passing the slug, so the same agent
 * showed `ZD` in one place and `AP` in another. Each surface here is mounted
 * with the real PortalAvatar and asserted on the name it draws from.
 *
 * A person's tile (a room message from a colleague) is NOT an agent's and
 * keeps the identity it was given.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { mount, flushPromises, RouterLinkStub } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'

// A chart library on the canvas import path reads matchMedia at load time, so
// it has to exist before the imports below are evaluated.
vi.hoisted(() => {
  window.matchMedia = window.matchMedia || ((q) => ({
    matches: false, media: q, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {},
  }))
})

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

import { useClientPortalStore } from '@/stores/clientPortal'
import PortalAvatar from '@/components/portal/PortalAvatar.vue'
import PortalAgentPicker from '@/components/portal/PortalAgentPicker.vue'
import PortalRail from '@/components/portal/PortalRail.vue'
import PortalRailAsks from '@/components/portal/PortalRailAsks.vue'
import PortalRoom from '@/components/portal/PortalRoom.vue'
import ProjectStewardCard from '@/components/portal/projects/ProjectStewardCard.vue'
import ProjectPage from '@/components/portal/projects/ProjectPage.vue'
import { useProjectsStore } from '@/stores/projects'
import PortalInboxPane from '@/components/portal/PortalInboxPane.vue'
import PortalInboxRoomCard from '@/components/portal/PortalInboxRoomCard.vue'
import { agentLabels } from '@/components/portal/portalInbox'
import PortalWork from '@/components/portal/PortalWork.vue'
import PortalLoops from '@/components/portal/PortalLoops.vue'
import PortalRailCanvas from '@/components/portal/PortalRailCanvas.vue'
import PortalRailFiles from '@/components/portal/PortalRailFiles.vue'
import { usePortalWorkStore } from '@/stores/portalWork'
import { usePortalLoopsStore } from '@/stores/portalLoops'
import { usePortalRailFeedsStore } from '@/stores/portalRailFeeds'
import { RAIL_TABS, visibleTabs } from '@/components/portal/portalRail'

globalThis.ResizeObserver = globalThis.ResizeObserver || class { observe() {} unobserve() {} disconnect() {} }

const LABELLED = { name: 'ap-ptl-desk', display_label: 'Zeta Desk', avatar_url: null }
const PLAIN = { name: 'ops-scout', display_label: null, avatar_url: null }
const ROSTER = [LABELLED, PLAIN]

const names = (w) => w.findAllComponents(PortalAvatar).map((c) => c.props('name'))

let store, router, wrapper
beforeEach(async () => {
  localStorage.clear()
  setActivePinia(createPinia())
  store = useClientPortalStore()
  store.agents = ROSTER
  router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:p(.*)*', component: { template: '<div />' } }],
  })
  await router.push('/workspace')
  await router.isReady()
})
afterEach(() => { wrapper?.unmount(); wrapper = null; document.body.innerHTML = '' })

describe('#5069 agent picker', () => {
  it('draws each agent from its label, the slug when it has none', () => {
    wrapper = mount(PortalAgentPicker, { props: { agents: ROSTER } })
    expect(names(wrapper)).toEqual(['Zeta Desk', 'ops-scout'])
    expect(wrapper.findAllComponents(PortalAvatar)[0].text()).toBe('ZD')
  })
})

describe('#5069 rail participant rows (room)', () => {
  it('the default body rows draw each participant from its label', async () => {
    const participants = ['ap-ptl-desk', 'ops-scout']
    const tabs = visibleTabs(RAIL_TABS, { isPlatform: true, participants, askCounts: {} })
    wrapper = mount(PortalRail, {
      props: { tabs, activeTab: 'work', open: true, participants, signals: {} },
      global: { plugins: [router] },
    })
    await flushPromises()
    const rows = wrapper.find('[data-testid="portal-rail-rows"]')
    expect(rows.exists()).toBe(true)
    expect(names(rows)).toEqual(['Zeta Desk', 'ops-scout'])
  })

  it('the Asks tab groups draw each participant from its label', async () => {
    store.asks = [{
      id: 'a1', agent_name: 'ap-ptl-desk', kind: 'question', status: 'pending', title: 'Ask a1',
      created_at: '2026-10-07T10:00:00Z', chat_id: 'main', raised_in_turn: false,
    }]
    store.asksLoaded = true
    wrapper = mount(PortalRailAsks, { props: { participants: ['ap-ptl-desk', 'ops-scout'] }, global: { plugins: [router] } })
    await flushPromises()
    const group = wrapper.find('[data-testid="portal-rail-asks-group-ap-ptl-desk"]')
    expect(group.exists()).toBe(true)
    expect(names(group)).toEqual(['Zeta Desk'])
    expect(group.text()).toContain('Zeta Desk')
  })
})

describe('#5069 room', () => {
  const ROOM = {
    id: 'room_1', name: 'Pricing review', status: 'open',
    participants: [
      { kind: 'user', identity: 'alice', role: 'moderator' },
      { kind: 'agent', identity: 'ap-ptl-desk' },
      { kind: 'agent', identity: 'ops-scout' },
    ],
    messages: [
      { seq: 1, sender_kind: 'user', sender_identity: 'bob@example.com', content: 'Привіт Світ' },
      { seq: 2, sender_kind: 'agent', sender_identity: 'ap-ptl-desk', content: 'On it.' },
    ],
    own_tags: {}, working: ['ap-ptl-desk'],
    you: { kind: 'user', identity: 'alice' },
  }

  it('agent tiles take the label; a colleague keeps their own name', async () => {
    store.portalToken = 'tok'
    store.fetchRoom = vi.fn(async () => JSON.parse(JSON.stringify(ROOM)))
    await router.push('/workspace/r/room_1')
    wrapper = mount(PortalRoom, {
      props: { roomId: 'room_1', roster: ROSTER },
      global: { plugins: [router] },
      attachTo: document.body,
    })
    await flushPromises()
    const drawn = names(wrapper)
    // Header participants, the agent's message and the working line.
    expect(drawn.filter((n) => n === 'Zeta Desk').length).toBeGreaterThanOrEqual(3)
    expect(drawn).toContain('ops-scout')
    expect(drawn).toContain('bob@example.com')
    expect(drawn).not.toContain('ap-ptl-desk')
  })

  it('the add-agent chips draw each agent that can be added from its label', async () => {
    store.portalToken = 'tok'
    const room = JSON.parse(JSON.stringify(ROOM))
    room.participants = room.participants.filter((p) => p.identity !== 'ap-ptl-desk')
    room.messages = []; room.working = []
    store.fetchRoom = vi.fn(async () => room)
    await router.push('/workspace/r/room_1')
    wrapper = mount(PortalRoom, { props: { roomId: 'room_1', roster: ROSTER }, global: { plugins: [router] }, attachTo: document.body })
    await flushPromises()
    expect(names(wrapper)).not.toContain('Zeta Desk')
    await wrapper.findAll('button').find((b) => b.text() === '+ Add agent').trigger('click')
    await flushPromises()
    expect(names(wrapper)).toContain('Zeta Desk')
    expect(names(wrapper)).not.toContain('ap-ptl-desk')
  })

  it("an agent's live work in the room draws its tile from the label", async () => {
    store.portalToken = 'tok'
    const room = JSON.parse(JSON.stringify(ROOM))
    room.messages = []
    store.fetchRoom = vi.fn(async () => room)
    const work = usePortalWorkStore()
    work.hasLoaded = true
    work.now = [{ id: 'w1', agent_name: 'ap-ptl-desk', chat_id: 'room_1', status: 'running', title: 'Now' }]
    await router.push('/workspace/r/room_1')
    wrapper = mount(PortalRoom, { props: { roomId: 'room_1', roster: ROSTER }, global: { plugins: [router], stubs: { PortalWorkCard: { template: '<div />' } } }, attachTo: document.body })
    await flushPromises()
    const live = wrapper.find('[data-testid="portal-room-work"]')
    expect(live.exists()).toBe(true)
    expect(names(live)).toEqual(['Zeta Desk'])
  })

  it('an agent that is not on the roster keeps its slug, a slug named like an object member included', async () => {
    store.portalToken = 'tok'
    const room = JSON.parse(JSON.stringify(ROOM))
    room.participants.push({ kind: 'agent', identity: 'constructor' })
    room.messages = [{ seq: 1, sender_kind: 'agent', sender_identity: 'constructor', content: 'Hello.' }]
    room.working = []
    store.fetchRoom = vi.fn(async () => room)
    await router.push('/workspace/r/room_1')
    wrapper = mount(PortalRoom, { props: { roomId: 'room_1', roster: ROSTER }, global: { plugins: [router] }, attachTo: document.body })
    await flushPromises()
    expect(names(wrapper).filter((n) => n === 'constructor').length).toBeGreaterThanOrEqual(2)
  })
})

describe('#5069 project steward card', () => {
  it('an agent steward draws from its label', () => {
    const project = {
      id: 'prj_1', created_by: 'alice@example.com',
      steward: { kind: 'agent', ref: 'ap-ptl-desk', last_sweep_at: null, schedule: { state: 'hidden' } },
      rollup: { by_status: {}, health: null, health_due: false },
      proposal: null,
    }
    wrapper = mount(ProjectStewardCard, {
      props: { project, myEmail: 'alice@example.com', labels: agentLabels(ROSTER) },
      global: { stubs: { RouterLink: RouterLinkStub } },
    })
    expect(names(wrapper)).toEqual(['Zeta Desk'])
  })
  it('the project page hands the label to the steward card and its Work on it list', async () => {
    const projects = useProjectsStore()
    projects.fetchProject = vi.fn()
    projects.pageState = vi.fn(() => ({ data: {
      id: 'prj_1', name: 'Q4 launch', goal: 'Ship it.', status: 'active', visibility: 'members',
      created_by: 'alice@example.com', updated_at: '2026-09-29T10:00:00Z', archived_at: null,
      steward: { kind: 'agent', ref: 'ap-ptl-desk', last_sweep_at: null, schedule: { state: 'hidden' } },
      rollup: { by_status: {}, health: null, health_due: false }, proposal: null,
      members: [{ email: 'alice@example.com', role: 'creator' }],
      agents: [{ agent_name: 'ap-ptl-desk', state: 'active' }, { agent_name: 'ops-scout', state: 'active' }],
      my_chats: [], rooms: [], others_chat_count: 0,
      can: { manage_members: true, manage_agents: true, edit: true, archive: true, work: true },
    }, loaded: true, loading: false, error: null, notFound: false }))
    wrapper = mount(ProjectPage, {
      props: { projectId: 'prj_1', myEmail: 'alice@example.com' },
      global: { stubs: { RouterLink: RouterLinkStub } },
      attachTo: document.body,
    })
    await flushPromises()
    expect(names(wrapper.findComponent(ProjectStewardCard))).toEqual(['Zeta Desk'])
    expect(names(wrapper.find('[data-testid="work-on-ap-ptl-desk"]'))).toEqual(['Zeta Desk'])
    expect(names(wrapper.find('[data-testid="work-on-ops-scout"]'))).toEqual(['ops-scout'])
  })
  it('the project page hands the labels to its Tasks tab', async () => {
    const projects = useProjectsStore()
    projects.fetchProject = vi.fn()
    projects.fetchTasks = vi.fn()
    projects.pageState = vi.fn(() => ({ data: {
      id: 'prj_1', name: 'Q4 launch', goal: 'Ship it.', status: 'active', visibility: 'members',
      created_by: 'alice@example.com', updated_at: '2026-09-29T10:00:00Z', archived_at: null,
      steward: { kind: 'person', ref: 'alice@example.com' },
      rollup: { by_status: {}, health: null, health_due: false }, proposal: null,
      members: [{ email: 'alice@example.com', role: 'creator' }],
      agents: [{ agent_name: 'ap-ptl-desk', state: 'active' }],
      my_chats: [], rooms: [], others_chat_count: 0,
      can: { manage_members: true, manage_agents: true, edit: true, archive: true, work: true },
    }, loaded: true, loading: false, error: null, notFound: false }))
    wrapper = mount(ProjectPage, {
      props: { projectId: 'prj_1', myEmail: 'alice@example.com' },
      global: { stubs: { RouterLink: RouterLinkStub, ProjectTasks: true } },
      attachTo: document.body,
    })
    await flushPromises()
    wrapper.findComponent({ name: 'OverflowTabs' }).vm.$emit('update:modelValue', 'tasks')
    await flushPromises()
    expect(wrapper.findComponent({ name: 'ProjectTasks' }).props('labels')).toEqual({ 'ap-ptl-desk': 'Zeta Desk', 'ops-scout': 'ops-scout' })
  })
})

describe('#5069 inbox pane', () => {
  const at = (m) => new Date(Date.now() - m * 60_000).toISOString()

  it("a chat's reply draws its agent from the label the pane is given", async () => {
    store.fetchHistory = vi.fn(async () => ({ messages: [
      { id: 'm1', role: 'user', content: 'hello', created_at: at(3) },
      { id: 'm2', role: 'assistant', content: 'Привіт Світ', created_at: at(2) },
    ] }))
    store.fetchSessionDeliverablesStrict = vi.fn(async () => [])
    wrapper = mount(PortalInboxPane, {
      props: {
        item: { type: 'thread', key: 'thread:s1', id: 's1', agent_name: 'ap-ptl-desk', n: 1, first_unread_message_id: 'm2' },
        agentLabel: 'Zeta Desk',
        labels: agentLabels(ROSTER),
      },
      global: { plugins: [router] },
    })
    await flushPromises()
    expect(names(wrapper)).toEqual(['Zeta Desk'])
  })

  it("a room's messages draw each agent from its label; a colleague keeps their name", async () => {
    store.fetchRoom = vi.fn(async (id) => ({
      id, name: 'Room', status: 'open', participants: [], own_tags: {}, working: [], message_count: 3,
      messages: [
        { id: 'm1', seq: 1, kind: 'message', sender_kind: 'agent', sender_identity: 'ap-ptl-desk', content: 'one', created_at: at(5) },
        { id: 'm2', seq: 2, kind: 'message', sender_kind: 'workspace_user', sender_identity: 'bob@example.com', content: 'two', created_at: at(4) },
        { id: 'm3', seq: 3, kind: 'message', sender_kind: 'agent', sender_identity: 'ops-scout', content: 'three', created_at: at(3) },
      ],
    }))
    wrapper = mount(PortalInboxRoomCard, {
      props: { item: { type: 'room', key: 'room:r1', id: 'r1', n: 3 }, labels: agentLabels(ROSTER) },
      global: { plugins: [router] },
    })
    await flushPromises()
    const drawn = names(wrapper)
    expect(drawn).toContain('Zeta Desk')
    expect(drawn).toContain('ops-scout')
    expect(drawn).not.toContain('ap-ptl-desk')
  })
})

describe('#5069 rail tab bodies in a room (one group per participant)', () => {
  const PARTICIPANTS = ['ap-ptl-desk', 'ops-scout']
  const body = async (Comp) => {
    wrapper = mount(Comp, {
      props: { participants: PARTICIPANTS },
      global: { plugins: [router], stubs: { CanvasPanel: true, PortalFilePreview: true, PortalWorkCard: { template: '<div />' } } },
    })
    await flushPromises()
    return names(wrapper)
  }

  it('Work: the Now and Earlier groups draw each participant from its label', async () => {
    const work = usePortalWorkStore()
    work.hasLoaded = true
    work.now = [{ id: 'w1', agent_name: 'ap-ptl-desk', status: 'running', title: 'Now' }]
    work.earlier = [{ id: 'w2', agent_name: 'ap-ptl-desk', status: 'success', title: 'Before' }]
    work.earlierTotal = 1
    const drawn = await body(PortalWork)
    expect(drawn.filter((n) => n === 'Zeta Desk').length).toBe(2)
    expect(drawn).toContain('ops-scout')
    expect(drawn).not.toContain('ap-ptl-desk')
  })

  it('Loops: each group draws its participant from its label', async () => {
    const loops = usePortalLoopsStore()
    loops.hasLoaded = true
    loops.loops = [{ id: 'l1', agent_name: 'ap-ptl-desk', status: 'running' }]
    const drawn = await body(PortalLoops)
    expect(drawn).toEqual(['Zeta Desk', 'ops-scout'])
  })

  it('Canvas: each section draws its participant from its label', async () => {
    const feeds = usePortalRailFeedsStore()
    feeds.hasLoaded = true
    feeds.canvases = { 'ap-ptl-desk': [{ id: 'c1', title: 'Board' }] }
    const drawn = await body(PortalRailCanvas)
    expect(drawn).toEqual(['Zeta Desk', 'ops-scout'])
  })

  it('Files: each section draws its participant from its label', async () => {
    const feeds = usePortalRailFeedsStore()
    feeds.hasLoaded = true
    const drawn = await body(PortalRailFiles)
    expect(drawn).toEqual(['Zeta Desk', 'ops-scout'])
  })
})

// A label map is a plain object, so a slug such as `constructor` must be looked up
// by own property: an inherited member is not a label, and the avatar needs a string.
describe('#5069 an agent off the roster keeps its slug, a slug named like an object member included', () => {
  const ODD = 'constructor'
  const mountBody = async (Comp) => {
    wrapper = mount(Comp, {
      props: { participants: [ODD, 'ops-scout'] },
      global: { plugins: [router], stubs: { CanvasPanel: true, PortalFilePreview: true, PortalWorkCard: { template: '<div />' } } },
    })
    await flushPromises()
    return names(wrapper)
  }

  it('rail participant rows', async () => {
    const participants = [ODD, 'ops-scout']
    const tabs = visibleTabs(RAIL_TABS, { isPlatform: true, participants, askCounts: {} })
    wrapper = mount(PortalRail, { props: { tabs, activeTab: 'work', open: true, participants, signals: {} }, global: { plugins: [router] } })
    await flushPromises()
    expect(names(wrapper.find('[data-testid="portal-rail-rows"]'))).toEqual([ODD, 'ops-scout'])
  })

  it('rail Asks groups', async () => {
    store.asks = [{ id: 'a1', agent_name: ODD, kind: 'question', status: 'pending', title: 'Ask a1', created_at: '2026-10-07T10:00:00Z', chat_id: 'main', raised_in_turn: false }]
    store.asksLoaded = true
    wrapper = mount(PortalRailAsks, { props: { participants: [ODD, 'ops-scout'] }, global: { plugins: [router] } })
    await flushPromises()
    expect(names(wrapper.find(`[data-testid="portal-rail-asks-group-${ODD}"]`))).toEqual([ODD])
  })

  it('rail Work', async () => {
    const work = usePortalWorkStore()
    work.hasLoaded = true
    work.now = [{ id: 'w1', agent_name: ODD, status: 'running', title: 'Now' }]
    expect(await mountBody(PortalWork)).toContain(ODD)
  })

  it('rail Loops', async () => {
    const loops = usePortalLoopsStore()
    loops.hasLoaded = true
    loops.loops = [{ id: 'l1', agent_name: ODD, status: 'running' }]
    expect(await mountBody(PortalLoops)).toEqual([ODD, 'ops-scout'])
  })

  it('rail Canvas', async () => {
    const feeds = usePortalRailFeedsStore()
    feeds.hasLoaded = true
    feeds.canvases = { [ODD]: [{ id: 'c1', title: 'Board' }] }
    expect(await mountBody(PortalRailCanvas)).toEqual([ODD, 'ops-scout'])
  })

  it('rail Files', async () => {
    const feeds = usePortalRailFeedsStore()
    feeds.hasLoaded = true
    expect(await mountBody(PortalRailFiles)).toEqual([ODD, 'ops-scout'])
  })

  it('project page: the Work on it list and the steward card', async () => {
    const projects = useProjectsStore()
    projects.fetchProject = vi.fn()
    projects.pageState = vi.fn(() => ({ data: {
      id: 'prj_1', name: 'Q4 launch', goal: 'Ship it.', status: 'active', visibility: 'members',
      created_by: 'alice@example.com', updated_at: '2026-09-29T10:00:00Z', archived_at: null,
      steward: { kind: 'agent', ref: ODD, last_sweep_at: null, schedule: { state: 'hidden' } },
      rollup: { by_status: {}, health: null, health_due: false }, proposal: null,
      members: [{ email: 'alice@example.com', role: 'creator' }],
      agents: [{ agent_name: ODD, state: 'active' }],
      my_chats: [], rooms: [], others_chat_count: 0,
      can: { manage_members: true, manage_agents: true, edit: true, archive: true, work: true },
    }, loaded: true, loading: false, error: null, notFound: false }))
    wrapper = mount(ProjectPage, { props: { projectId: 'prj_1', myEmail: 'alice@example.com' }, global: { stubs: { RouterLink: RouterLinkStub } }, attachTo: document.body })
    await flushPromises()
    expect(names(wrapper.find(`[data-testid="work-on-${ODD}"]`))).toEqual([ODD])
    expect(names(wrapper.findComponent(ProjectStewardCard))).toEqual([ODD])
  })

  it('steward card given no labels at all', () => {
    const project = {
      id: 'prj_1', created_by: 'alice@example.com',
      steward: { kind: 'agent', ref: ODD, last_sweep_at: null, schedule: { state: 'hidden' } },
      rollup: { by_status: {}, health: null, health_due: false }, proposal: null,
    }
    wrapper = mount(ProjectStewardCard, { props: { project, myEmail: 'alice@example.com' }, global: { stubs: { RouterLink: RouterLinkStub } } })
    expect(names(wrapper)).toEqual([ODD])
  })

  it('inbox chat pane', async () => {
    const at = (m) => new Date(Date.now() - m * 60_000).toISOString()
    store.fetchHistory = vi.fn(async () => ({ messages: [
      { id: 'm1', role: 'user', content: 'hello', created_at: at(3) },
      { id: 'm2', role: 'assistant', content: 'hi', created_at: at(2) },
    ] }))
    store.fetchSessionDeliverablesStrict = vi.fn(async () => [])
    wrapper = mount(PortalInboxPane, {
      props: { item: { type: 'thread', key: 'thread:s1', id: 's1', agent_name: ODD, n: 1, first_unread_message_id: 'm2' }, labels: {} },
      global: { plugins: [router] },
    })
    await flushPromises()
    expect(names(wrapper)).toEqual([ODD])
  })

  it('inbox room card', async () => {
    const at = (m) => new Date(Date.now() - m * 60_000).toISOString()
    store.fetchRoom = vi.fn(async (id) => ({
      id, name: 'Room', status: 'open', participants: [], own_tags: {}, working: [], message_count: 1,
      messages: [{ id: 'm1', seq: 1, kind: 'message', sender_kind: 'agent', sender_identity: ODD, content: 'one', created_at: at(5) }],
    }))
    wrapper = mount(PortalInboxRoomCard, { props: { item: { type: 'room', key: 'room:r1', id: 'r1', n: 1 }, labels: {} }, global: { plugins: [router] } })
    await flushPromises()
    expect(names(wrapper)).toEqual([ODD])
  })
})
