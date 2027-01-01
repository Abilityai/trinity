// @vitest-environment jsdom
/**
 * The project header's Tracker link. The address is a project field that
 * members and agents set; the page links it only when it is a web address
 * (`utils/webLink.js`), whatever the server happened to store. The project
 * form applies the same rule when the address is saved, so an address the
 * page would not link is named in the form instead of disappearing.
 * Harness copied from `projectHeaderLayout4597.mount.spec.js`.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'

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

import { useProjectsStore } from '@/stores/projects'
import ProjectPage from '@/components/portal/projects/ProjectPage.vue'
import ProjectCreateModal from '@/components/portal/projects/ProjectCreateModal.vue'

const project = (tracker_url) => ({
  id: 'prj_1', name: 'Q4 launch', goal: 'Ship it.', status: 'active', visibility: 'members',
  created_by: 'eva@example.com', updated_at: '2026-09-29T10:00:00Z', archived_at: null, steward: null,
  members: [{ email: 'eva@example.com', role: 'creator' }],
  agents: [{ agent_name: 'scout', state: 'active' }],
  my_chats: [], rooms: [], others_chat_count: 0, tracker_url,
  can: { manage_members: true, manage_agents: true, edit: true, archive: true, work: true },
})

globalThis.ResizeObserver = globalThis.ResizeObserver || class {
  observe() {}
  unobserve() {}
  disconnect() {}
}

async function mountPage(trackerUrl) {
  const projects = useProjectsStore()
  projects.fetchProject = vi.fn()
  projects.pageState = vi.fn(() => ({ data: project(trackerUrl), loaded: true, loading: false, error: null, notFound: false }))
  const w = mount(ProjectPage, { props: { projectId: 'prj_1', myEmail: 'eva@example.com' }, attachTo: document.body })
  await flushPromises()
  return w
}

const tracker = (w) => w.findAll('a').filter((a) => a.text() === 'Tracker')

beforeEach(() => {
  document.body.innerHTML = ''
  setActivePinia(createPinia())
  vi.clearAllMocks()
})

describe('the project Tracker link', () => {
  it('links a web address', async () => {
    const w = await mountPage('https://github.com/acme/app/issues/7')
    const links = tracker(w)
    expect(links).toHaveLength(1)
    expect(links[0].attributes('href')).toBe('https://github.com/acme/app/issues/7')
  })

  it.each(['file:///tmp/tracker', 'data:text/plain,hello', ''])('is absent for %o', async (url) => {
    const w = await mountPage(url)
    expect(tracker(w)).toHaveLength(0)
  })
})

// Addresses the page does not link although they read as web addresses.
const NOT_LINKED = ['https://wiki.example/Übersicht', 'https://bücher.example/issues', 'https://example.com./issues/7']

describe('saving the Tracker address', () => {
  const field = (id) => document.getElementById(id)
  const type = async (id, value) => {
    field(id).value = value
    field(id).dispatchEvent(new Event('input'))
    await flushPromises()
  }
  const save = async () => {
    document.querySelector('[data-testid="project-create-form"]').dispatchEvent(new Event('submit'))
    await flushPromises()
  }
  const trackerError = () => field('project-tracker-error')?.textContent.trim() || ''

  async function openNew(trackerUrl) {
    const projects = useProjectsStore()
    projects.create = vi.fn().mockResolvedValue({ id: 'prj_2' })
    mount(ProjectCreateModal, { props: { modelValue: true, myEmail: 'eva@example.com', agents: [] }, attachTo: document.body })
    await flushPromises()
    await type('project-name', 'Q4 launch')
    await type('project-goal', 'Ship it.')
    await type('project-tracker', trackerUrl)
    return projects
  }

  it('saves a web address the page links', async () => {
    const projects = await openNew('https://github.com/acme/app/issues/7')
    await save()
    expect(trackerError()).toBe('')
    expect(projects.create).toHaveBeenCalledWith(expect.objectContaining({ tracker_url: 'https://github.com/acme/app/issues/7' }))
  })

  it.each(NOT_LINKED)('names %s in the form and does not save it', async (url) => {
    const projects = await openNew(url)
    await save()
    expect(trackerError()).toMatch(/https:\/\//)
    expect(projects.create).not.toHaveBeenCalled()
  })

  it.each(NOT_LINKED)('names an already saved %s when the project is edited', async (url) => {
    const projects = useProjectsStore()
    projects.update = vi.fn().mockResolvedValue({})
    mount(ProjectCreateModal, {
      props: { modelValue: true, myEmail: 'eva@example.com', agents: [], project: project(url) },
      attachTo: document.body,
    })
    await flushPromises()
    await save()
    expect(trackerError()).toMatch(/https:\/\//)
    expect(projects.update).not.toHaveBeenCalled()
  })
})
