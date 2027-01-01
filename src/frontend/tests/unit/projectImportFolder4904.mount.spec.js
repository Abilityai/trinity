// @vitest-environment jsdom
/**
 * trinity#4904 — importing an agent's folder project, mounted.
 *
 * An import that dropped the goal, the tasks and the log opened the project as
 * if nothing was missing, and the folder could not be imported again.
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
  return { default: Object.assign(mk(), { create: mk }) }
})

import { useProjectsStore } from '@/stores/projects'
import ProjectImportModal from '@/components/portal/projects/ProjectImportModal.vue'

globalThis.ResizeObserver = globalThis.ResizeObserver || class { observe() {} unobserve() {} disconnect() {} }

const q = (sel) => document.querySelector(sel)
const buttons = (label) => [...document.querySelectorAll('button')].filter((b) => b.textContent.trim() === label)
const folder = (over = {}) => ({ path: 'project_files/q4', name: 'Q4', already_imported: false, can_import_again: false, ...over })
const FULL = { id: 'prj_1', name: 'Q4', imported: { goal: true, tasks: 2, log_entries: 1, decisions: 0 }, skipped: [] }
let store

beforeEach(() => {
  document.body.innerHTML = ''
  setActivePinia(createPinia())
  vi.clearAllMocks()
  store = useProjectsStore()
})

async function open(candidates) {
  vi.spyOn(store, 'importCandidates').mockResolvedValue(candidates)
  const w = mount(ProjectImportModal, { props: { modelValue: false, agents: ['a-alice'] }, attachTo: document.body })
  await w.setProps({ modelValue: true })
  await flushPromises()
  return w
}

async function press(label) {
  buttons(label)[0].click()
  await flushPromises()
}

describe('importing a folder project', () => {
  it('opens the project at once when nothing was left out', async () => {
    vi.spyOn(store, 'importProject').mockResolvedValue(FULL)
    const w = await open([folder()])
    await press('Import')
    expect(w.emitted('imported')).toEqual([[FULL]])
  })

  it('a server that reports nothing yet still opens the project', async () => {
    const old = { id: 'prj_1', name: 'Q4' }
    vi.spyOn(store, 'importProject').mockResolvedValue(old)
    const w = await open([folder()])
    await press('Import')
    expect(w.emitted('imported')).toEqual([[old]])
  })

  it('says what came over and names each file left out, then opens on request', async () => {
    const out = {
      ...FULL, imported: { goal: false, tasks: 1, log_entries: 0, decisions: 2 },
      skipped: [{ file: 'project.md', reason: 'no goal found' }, { file: 'brief.pdf', reason: 'not part of a project folder' }],
    }
    vi.spyOn(store, 'importProject').mockResolvedValue(out)
    const w = await open([folder()])
    await press('Import')
    expect(w.emitted('imported')).toBeUndefined()
    const text = q('[data-testid="project-import-folder-result"]').textContent
    for (const s of ['no goal, 1 task, 0 log entries, 2 decisions', 'project.md', 'no goal found', 'brief.pdf', 'not part of a project folder']) {
      expect(text).toContain(s)
    }
    await press('Open the project')
    expect(w.emitted('imported')).toEqual([[out]])
  })

  it('offers an imported folder again only when the server says it may be', async () => {
    const spy = vi.spyOn(store, 'importProject').mockResolvedValue(FULL)
    await open([
      folder({ already_imported: true }),
      folder({ path: 'project_files/empty', already_imported: true, can_import_again: true }),
    ])
    expect(buttons('Import')).toHaveLength(0)
    expect(buttons('Import again')).toHaveLength(1)
    await press('Import again')
    expect(spy).toHaveBeenCalledWith('a-alice', 'project_files/empty')
  })
})
