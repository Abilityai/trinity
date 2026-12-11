// @vitest-environment jsdom
/**
 * A skills-library source's own credential (requirements/skills.md §21.1.7).
 *
 * Mounts the real Settings panel over a mocked API client and proves the
 * write-only contract on screen: the token is sent once (create or PUT), the
 * input is password-masked and cleared after saving, nothing the API returns
 * carries it, a source with one shows a badge, and removing one goes through a
 * confirm before the PUT that clears it.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const TOKEN = 'glpat-placeholder-0000'
let sources
const calls = []

vi.mock('@/api', () => ({
  default: {
    get: vi.fn(async (url) => {
      calls.push(['GET', url])
      return { data: { sources, skill_count: 0, shadowed_count: 0 } }
    }),
    post: vi.fn(async (url, body) => {
      calls.push(['POST', url, body])
      sources = [...sources, { id: 'src_new', name: body.name, url: body.url, ref: body.ref, ref_type: body.ref_type, enabled: true, has_credential: !!body.credential_token }]
      return { data: {} }
    }),
    put: vi.fn(async (url, body) => {
      calls.push(['PUT', url, body])
      sources = sources.map(s => ({ ...s, has_credential: body.clear_credential ? false : (body.credential_token ? true : s.has_credential) }))
      return { data: {} }
    }),
    delete: vi.fn(async () => ({ data: {} })),
  },
}))

import SkillSourcesPanel from '@/components/SkillSourcesPanel.vue'

async function panel () {
  const w = mount(SkillSourcesPanel, { attachTo: document.body })
  await flushPromises()
  return w
}
const field = (w, id) => w.find(`[data-testid="${id}"] input, input[data-testid="${id}"]`)

beforeEach(() => {
  setActivePinia(createPinia())
  calls.length = 0
  document.body.innerHTML = ''
  sources = [{ id: 'src_1', name: 'team', url: 'https://gitlab.com/example-group/skills', ref: 'main', ref_type: 'branch', enabled: true, has_credential: false }]
})

describe('per-source credential', () => {
  it('sets a credential through PUT, masked, and clears the input after saving', async () => {
    const w = await panel()
    expect(w.find('[data-testid="skill-source-credential-badge-src_1"]').exists()).toBe(false)
    await w.find('[data-testid="skill-source-credential-toggle-src_1"]').trigger('click')
    const token = field(w, 'skill-source-credential-token')
    expect(token.attributes('type')).toBe('password')
    expect(field(w, 'skill-source-credential-username').attributes('placeholder')).toBe('oauth2')
    await token.setValue(TOKEN)
    await field(w, 'skill-source-credential-username').setValue('gitlab+deploy-token-1')
    await w.find('[data-testid="skill-source-credential-save"]').trigger('click')
    await flushPromises()
    expect(calls).toContainEqual(['PUT', '/api/skills/sources/src_1', { credential_token: TOKEN, credential_username: 'gitlab+deploy-token-1' }])
    expect(w.find('[data-testid="skill-source-credential-editor-src_1"]').exists()).toBe(false)
    expect(w.find('[data-testid="skill-source-credential-badge-src_1"]').exists()).toBe(true)
    expect(w.html()).not.toContain(TOKEN)
  })

  it('save stays disabled until a token is typed; a username alone sends nothing', async () => {
    const w = await panel()
    await w.find('[data-testid="skill-source-credential-toggle-src_1"]').trigger('click')
    await field(w, 'skill-source-credential-username').setValue('someone')
    expect(w.find('[data-testid="skill-source-credential-save"]').attributes('disabled')).toBeDefined()
    expect(calls.filter(c => c[0] === 'PUT')).toEqual([])
  })

  it('removing a credential asks first, then PUTs clear_credential', async () => {
    sources[0].has_credential = true
    const w = await panel()
    await w.find('[data-testid="skill-source-credential-toggle-src_1"]').trigger('click')
    await w.find('[data-testid="skill-source-credential-clear"]').trigger('click')
    await flushPromises()
    expect(calls.filter(c => c[0] === 'PUT')).toEqual([])
    const confirm = [...document.querySelectorAll('button')].find(b => b.textContent.trim() === 'Remove credential' && b.closest('[role="dialog"], [role="alertdialog"]'))
    expect(confirm).toBeTruthy()
    confirm.click()
    await flushPromises()
    expect(calls).toContainEqual(['PUT', '/api/skills/sources/src_1', { clear_credential: true }])
    expect(w.find('[data-testid="skill-source-credential-badge-src_1"]').exists()).toBe(false)
  })

  it('the add form sends the token only when one is given', async () => {
    const w = await panel()
    const add = w.findAll('button').find(b => b.text().includes('Add a skills repository'))
    await add.trigger('click')
    const inputs = w.findAll('input')
    await inputs[0].setValue('plain')
    await inputs[1].setValue('https://github.com/example-org/skills')
    expect(field(w, 'skill-source-add-username').attributes('placeholder')).toBe('x-access-token')
    await w.findAll('button').find(b => b.text() === 'Add source').trigger('click')
    await flushPromises()
    const post = calls.find(c => c[0] === 'POST')
    expect(post[2]).toEqual({ name: 'plain', url: 'https://github.com/example-org/skills', ref: 'main', ref_type: 'branch' })
  })

  it('the add form sends a token and username together', async () => {
    const w = await panel()
    await w.findAll('button').find(b => b.text().includes('Add a skills repository')).trigger('click')
    const inputs = w.findAll('input')
    await inputs[0].setValue('team2')
    await inputs[1].setValue('https://gitlab.com/example-group/other')
    await field(w, 'skill-source-add-token').setValue(TOKEN)
    await field(w, 'skill-source-add-username').setValue('gitlab+deploy-token-2')
    await w.findAll('button').find(b => b.text() === 'Add source').trigger('click')
    await flushPromises()
    const post = calls.find(c => c[0] === 'POST')
    expect(post[2].credential_token).toBe(TOKEN)
    expect(post[2].credential_username).toBe('gitlab+deploy-token-2')
    expect(w.html()).not.toContain(TOKEN)
  })
})
