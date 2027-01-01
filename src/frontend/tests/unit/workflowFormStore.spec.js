// @vitest-environment jsdom
/**
 * trinity-enterprise#1655 — the create-and-change form's store actions and
 * routes: the three reads (catalog, form, check) and the two saves go to the
 * module's routes through the single API client; a save's refusal carries the
 * server's sentence and the step it concerns; `/new` and `/:slug/edit` resolve
 * to the form, not to the `/:slug` page, behind the same entitlement gate.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn() }))
vi.mock('axios', () => {
  const inst = {
    get: (...a) => http.get(...a),
    post: (...a) => http.post(...a),
    put: (...a) => http.put(...a),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    defaults: { headers: { common: {} } },
  }
  return { default: { ...inst, create: () => inst } }
})

import { useWorkflowsStore, setReader } from '../../src/stores/workflows'

const B = '/api/enterprise/workflows'

beforeEach(() => {
  setActivePinia(createPinia())
  setReader(null)
  http.get.mockReset()
  http.post.mockReset()
  http.put.mockReset()
})

describe('the form reads', () => {
  it('catalog, form (by slug → id) and check hit the module routes', async () => {
    http.get.mockImplementation(async (url) => {
      if (url === `${B}/catalog`) return { data: { agents: [], examples: [] } }
      if (url === `${B}/by-slug/release-note`) return { data: { id: 'wf_1' } }
      if (url === `${B}/wf_1/form`) return { data: { editable: true, definition: { slug: 'release-note' } } }
      throw new Error(url)
    })
    http.post.mockResolvedValue({ data: { ok: true, refusals: [], agents: [] } })
    const s = useWorkflowsStore()
    await s.loadCatalog()
    expect(s.catalog.data).toEqual({ agents: [], examples: [] })
    await s.loadForm('release-note')
    expect(s.form.data.editable).toBe(true)
    const body = { slug: 'x', name: 'X', stations: [] }
    const r = await s.checkDeclaration(body, 'wf_1')
    expect(r).toEqual({ ok: true, data: { ok: true, refusals: [], agents: [] } })
    expect(http.post).toHaveBeenCalledWith(`${B}/check`, body, { params: { workflow_id: 'wf_1' } })
  })
})

describe('the saves', () => {
  it('create posts the declaration; a refusal carries its sentence and step', async () => {
    const s = useWorkflowsStore()
    http.post.mockResolvedValueOnce({ data: { workflow: { id: 'wf_9', slug: 'x' } } })
    expect(await s.createWorkflow({ slug: 'x' })).toEqual({ ok: true, workflow: { id: 'wf_9', slug: 'x' } })
    expect(http.post).toHaveBeenCalledWith(B, { slug: 'x' })
    http.post.mockRejectedValueOnce({ response: { status: 422, data: { detail: { code: 'playbook_not_found', message: 'Station a: ruby has no playbook nope.', station: 'a' } } } })
    const bad = await s.createWorkflow({ slug: 'x' })
    expect(bad.ok).toBe(false)
    expect(bad.refusal).toMatchObject({ code: 'playbook_not_found', step: 'a', message: 'Station a: ruby has no playbook nope.' })
  })

  it('change puts the version; the limits act is its own put', async () => {
    const s = useWorkflowsStore()
    http.put.mockResolvedValue({ data: {} })
    await s.saveVersion('wf_1', { slug: 'x' })
    await s.setLimits('wf_1', { open_runs: 4 })
    expect(http.put.mock.calls).toEqual([[`${B}/wf_1`, { slug: 'x' }], [`${B}/wf_1/limits`, { open_runs: 4 }]])
  })
})

describe('the routes', () => {
  it('/new and /:slug/edit open the form, gated like the other workflow pages', async () => {
    const { default: router } = await import('../../src/router/index.js')
    const n = router.resolve('/enterprise/workflows/new')
    const e = router.resolve('/enterprise/workflows/release-note/edit')
    const d = router.resolve('/enterprise/workflows/release-note')
    expect(n.name).toBe('EnterpriseWorkflowNew')
    expect(e.name).toBe('EnterpriseWorkflowEdit')
    expect(e.params.slug).toBe('release-note')
    expect(d.name).toBe('EnterpriseWorkflow')
    expect(n.meta.requiresEntitlement).toBe(d.meta.requiresEntitlement)
    expect(e.meta.requiresEntitlement).toBe('workflow_runs')
  })
})
