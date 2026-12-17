// @vitest-environment jsdom
/**
 * trinity-enterprise#1421 — Settings says when private access set External MCP
 * access (validation WnQ8teRBZzxbQK2wgTJXXQ, warning 2), mounted.
 *
 *  - on because the door is closed: the source line names private access, not
 *    "set here", and the Clear hint says Clear keeps it off for good;
 *  - after an admin's Clear of that value: the line says private access will
 *    not turn it on again (trinity-pm ruling b), until they turn it on here;
 *  - an admin's own value reads as before, and on a closed instance (private
 *    access follows it) the Clear hint says access stays off.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'

const apiMock = vi.hoisted(() => ({
  get: vi.fn(),
  put: vi.fn(),
  delete: vi.fn(),
}))
vi.mock('@/api', () => ({ default: apiMock }))
vi.mock('axios', () => ({ default: { get: vi.fn(async () => ({ data: { url: null, default_url: '' } })) } }))

import McpKeysTab from '@/components/settings/McpKeysTab.vue'
import { useAuthStore } from '@/stores/auth'

const ADVERTISED = 'https://trinity.example.com/mcp'

function state(overrides = {}) {
  return {
    enabled: true,
    source: 'settings',
    env_value: null,
    advertised_url: ADVERTISED,
    raw_port_bind_address: null,
    ...overrides,
  }
}

let w

async function render(role, initial) {
  setActivePinia(createPinia())
  const auth = useAuthStore()
  auth.user = { username: 'admin', role }
  auth.token = 'jwt-1101'
  apiMock.get.mockImplementation(async (url) => {
    if (url === '/api/settings/mcp-external-access') return { data: initial }
    throw new Error(`unexpected GET ${url}`)
  })
  // One key already exists, so ensure-default does not open the created-key modal.
  globalThis.fetch = vi.fn(async () => ({
    ok: true,
    json: async () => [{ id: 'k1', name: 'default', key_prefix: 'trinity_mcp_x', scope: 'user', is_active: true,
      created_at: '2026-11-01T09:00:00Z', last_used_at: null, usage_count: 0 }],
  }))
  w = mount(McpKeysTab, { attachTo: document.body })
  await flushPromises()
  return w
}

const findSwitch = () => w.find('button[role="switch"][aria-label*="External MCP access"]')
const findButton = (text) => w.findAll('button').find((b) => b.text() === text)
const snippet = () => w.find('[data-testid="mcp-connection-snippet"]')
const offCallout = () => w.find('[data-testid="mcp-external-access-off"]')

beforeEach(() => { vi.clearAllMocks() })
afterEach(() => { w?.unmount(); w = null; document.body.innerHTML = '' })

const sourceLine = () => w.find('[data-testid="mcp-external-access-source"]').text()

describe('ent#1421 who set External MCP access', () => {
  it('names private access when it turned access on', async () => {
    await render('admin', state({ set_by: 'private_access' }))
    expect(sourceLine()).toContain('turned on by private access')
    expect(sourceLine()).not.toContain('set here')
    expect(w.text()).toContain('private access will not turn it on again')
    expect(findButton('Clear').exists()).toBe(true)
  })

  it('says the same to a non-admin, who has no switch', async () => {
    await render('user', state({ set_by: 'private_access' }))
    expect(findSwitch().exists()).toBe(false)
    expect(sourceLine()).toContain('turned on by private access')
  })

  it('after a Clear of that value, says private access will not turn it on again', async () => {
    await render('admin', state({ enabled: false, source: 'default', set_by: null, declined_by: 'private_access' }))
    expect(sourceLine()).toContain('Off')
    expect(sourceLine()).toContain('private access will not turn it on again')
  })

  it("leaves an admin's own value reading as before", async () => {
    await render('admin', state({ set_by: null, declined_by: null }))
    expect(sourceLine()).toBe('On — set here')
    expect(w.text()).toContain('the environment or the default then decides')
  })

  it("says Clear leaves access off when the admin's own value stands on a closed instance", async () => {
    // trinity-pm ruling on the dev path: every Clear while closed is the admin's choice.
    await render('admin', state({ enabled: false, set_by: null, followed_by: 'private_access', declined_by: null }))
    expect(sourceLine()).toBe('Off — set here; agents are unaffected')
    expect(w.text()).toContain('leaves access off; private access will not turn it on again')
    expect(w.text()).not.toContain('the environment or the default then decides')
  })
})
