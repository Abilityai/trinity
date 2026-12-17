// @vitest-environment jsdom
/**
 * trinity-enterprise#1655 (follow-up) — a workflow is archived, never deleted.
 * The workflow page offers Archive beside Pause behind a confirm that says what
 * stops and what is kept; an archived workflow's page shows one plain line and
 * Restore in place of Start a run / Pause; the list has an Archived filter,
 * off by default. Nothing rendered is a code or an id.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises, RouterLinkStub } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { reactive } from 'vue'

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
vi.mock('axios', () => {
  const inst = {
    get: (...a) => http.get(...a),
    post: (...a) => http.post(...a),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    defaults: { headers: { common: {} } },
  }
  return { default: { ...inst, create: () => inst } }
})
globalThis.ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} }
const route = reactive({ params: { slug: 'release-note-x1' } })
vi.mock('vue-router', async (orig) => ({ ...(await orig()), useRoute: () => route, useRouter: () => ({ push: vi.fn() }) }))

import WorkflowDetail from '../../src/views/enterprise/workflows/WorkflowDetail.vue'
import WorkflowsList from '../../src/views/enterprise/workflows/WorkflowsList.vue'
import { setReader, useWorkflowsStore } from '../../src/stores/workflows'

const stubs = { NavBar: true, 'router-link': RouterLinkStub, RouterLink: RouterLinkStub }
const mountDetail = () => mount(WorkflowDetail, { global: { stubs }, attachTo: document.body })
const NEVER = /release-note-x1|wf-id-1|archive_run_open|workflow_archived|not_workflow_starter/

const STEPS = [{ key: 'st_draft', name: 'Draft the note', agent: 'ruby', playbook: 'Draft note', kind: 'ai',
  kind_label: 'AI', kind_text: 'x', after: [], after_names: [], approval: null, irreversible: false, open_runs: 0 }]
const OVERVIEW = (extra = {}) => ({
  id: 'wf-id-1', slug: 'release-note-x1', name: 'Release note', status: 'active', status_text: 'Active',
  version_no: 3, steps: STEPS, tiles: [], recent_runs: [], summary_text: '1 step.',
  may: { start: true, pause: true, resume: false, archive: true, restore: false }, ...extra,
})
const ARCHIVED = () => OVERVIEW({
  status: 'archived', status_text: 'Archived: its schedule is off and no run starts. Its runs and history are kept.',
  archived: true,
  archived_text: 'Archived. Its schedule is off and no run starts. Its runs, steps, setup history and measures are kept.',
  may: { start: false, pause: false, resume: false, archive: false, restore: true },
})
const buttons = (w) => w.get('[data-testid="workflow-actions"]').findAll('button').map((b) => b.text())
const press = async (w, label) => {
  await w.get('[data-testid="workflow-actions"]').findAll('button').find((b) => b.text() === label).trigger('click')
  await flushPromises()
}

beforeEach(() => {
  setActivePinia(createPinia())
  setReader(null)
  http.get.mockReset()
  http.post.mockReset()
  document.body.innerHTML = ''
  route.params = { slug: 'release-note-x1' }
})

describe('the workflow page: Archive', () => {
  it('Archive shows beside Pause with may.archive, and not without it', async () => {
    setReader({ workflow: async () => OVERVIEW() })
    const w = mountDetail()
    await flushPromises()
    expect(buttons(w)).toEqual(['Pause', 'Archive', 'Start a run'])

    setActivePinia(createPinia())
    setReader({ workflow: async () => OVERVIEW({ may: { start: true, pause: true, resume: false, archive: false } }) })
    const n = mountDetail()
    await flushPromises()
    expect(buttons(n)).not.toContain('Archive')
  })

  it('Archive asks first, saying what stops and what is kept; cancel posts nothing', async () => {
    setReader({ workflow: async () => OVERVIEW() })
    const w = mountDetail()
    await flushPromises()
    await press(w, 'Archive')
    const dialog = document.querySelector('[data-testid="workflow-archive-dialog"]')
    expect(dialog).not.toBeNull()
    const text = dialog.textContent
    expect(text).toMatch(/schedule/i)
    expect(text).toMatch(/no new run/i)
    expect(text).toMatch(/kept/i)
    expect(text).toMatch(/paused/i)
    document.querySelector('[data-testid="workflow-archive-cancel"]').click()
    await flushPromises()
    expect(http.post).not.toHaveBeenCalled()
    expect(document.querySelector('[data-testid="workflow-archive-dialog"]')).toBeNull()
  })

  it('confirming posts to the archive route; a refusal shows the server sentence', async () => {
    setReader({ workflow: async () => OVERVIEW() })
    http.post.mockRejectedValueOnce({ response: { status: 409, data: { detail: {
      code: 'archive_run_open', message: 'Run 3 is still going. Stop it or let it finish first.' } } } })
    const w = mountDetail()
    await flushPromises()
    await press(w, 'Archive')
    document.querySelector('[data-testid="workflow-archive-confirm"]').click()
    await flushPromises()
    expect(http.post).toHaveBeenCalledTimes(1)
    expect(http.post.mock.calls[0][0]).toBe('/api/enterprise/workflows/wf-id-1/archive')
    expect(w.get('[data-testid="workflow-refusal"]').text()).toBe('Run 3 is still going. Stop it or let it finish first.')
    expect(w.text()).not.toMatch(NEVER)
  })
})

describe('the workflow page: archived', () => {
  it('shows one plain line and Restore, never Start a run or Pause', async () => {
    setReader({ workflow: async () => ARCHIVED() })
    const w = mountDetail()
    await flushPromises()
    expect(w.get('[data-testid="workflow-archived"]').text())
      .toBe('Archived. Its schedule is off and no run starts. Its runs, steps, setup history and measures are kept.')
    expect(buttons(w)).toEqual(['Restore'])
    expect(w.text()).not.toMatch(NEVER)
  })

  it('Restore posts to the restore route', async () => {
    setReader({ workflow: async () => ARCHIVED() })
    http.post.mockResolvedValueOnce({ data: { archived: false } })
    const w = mountDetail()
    await flushPromises()
    await press(w, 'Restore')
    expect(http.post.mock.calls[0][0]).toBe('/api/enterprise/workflows/wf-id-1/restore')
  })

  it('a live workflow shows no archived line', async () => {
    setReader({ workflow: async () => OVERVIEW() })
    const w = mountDetail()
    await flushPromises()
    expect(w.find('[data-testid="workflow-archived"]').exists()).toBe(false)
  })
})

describe('the list: the Archived filter', () => {
  const ITEM = (name, status) => ({ id: `id-${name}`, slug: name, name, status, status_text: status, steps: [], agents: [] })

  it('is off by default and the list reads without archived; on, it reads only the archived', async () => {
    http.get.mockImplementation(async (url, opts) => ({
      data: { workflows: opts?.params?.archived ? [ITEM('Old one', 'archived')] : [ITEM('Live one', 'active')] },
    }))
    const w = mount(WorkflowsList, { global: { stubs } })
    await flushPromises()
    const toggle = w.get('[data-testid="workflow-filter-archived"]')
    expect(toggle.text()).toBe('Archived')
    expect(toggle.attributes('aria-pressed')).toBe('false')
    expect(http.get.mock.calls[0][1]?.params?.archived).toBeFalsy()
    expect(w.text()).toContain('Live one')

    await toggle.trigger('click')
    await flushPromises()
    expect(toggle.attributes('aria-pressed')).toBe('true')
    const last = http.get.mock.calls.at(-1)
    expect(last[0]).toBe('/api/enterprise/workflows')
    expect(last[1].params.archived).toBe(true)
    expect(w.text()).toContain('Old one')
    expect(w.text()).not.toContain('Live one')

    await toggle.trigger('click')
    await flushPromises()
    expect(http.get.mock.calls.at(-1)[1]?.params?.archived).toBeFalsy()
    expect(w.text()).toContain('Live one')
  })

  it('the archived empty state says its line once and offers no "New workflow" (ent#1655 F2)', async () => {
    http.get.mockImplementation(async (url, opts) => ({
      data: opts?.params?.archived ? { workflows: [], empty_text: 'No archived workflows.' }
        : { workflows: [], empty_text: 'No workflow you can see yet.' },
    }))
    const w = mount(WorkflowsList, { global: { stubs } })
    await flushPromises()
    expect(w.find('[data-testid="workflow-new-empty"]').exists()).toBe(true)     // the live empty state offers it
    await w.get('[data-testid="workflow-filter-archived"]').trigger('click')
    await flushPromises()
    expect((w.text().match(/No archived workflows/g) || []).length).toBe(1)
    expect(w.find('[data-testid="workflow-new-empty"]').exists()).toBe(false)
  })

  it('the store keeps the filter for the follow refresh', async () => {
    http.get.mockResolvedValue({ data: { workflows: [] } })
    const s = useWorkflowsStore()
    expect(s.listArchived).toBe(false)
    s.listArchived = true
    await s.loadList()
    expect(http.get.mock.calls.at(-1)[1].params.archived).toBe(true)
  })
})

describe('the store: archive and restore acts', () => {
  it('maps archive and restore to their routes', async () => {
    http.get.mockResolvedValue({ data: OVERVIEW() })
    http.post.mockResolvedValue({ data: {} })
    const s = useWorkflowsStore()
    await s.loadWorkflow('release-note-x1')
    expect((await s.act('archive')).ok).toBe(true)
    expect((await s.act('restore')).ok).toBe(true)
    expect(http.post.mock.calls.map((c) => c[0])).toEqual([
      '/api/enterprise/workflows/wf-id-1/archive', '/api/enterprise/workflows/wf-id-1/restore'])
  })
})
