// @vitest-environment jsdom
/**
 * The connector panel, mounted (abilityai/trinity-enterprise#1753). The
 * connector is one switch, whether people come with a key or signed in, so it
 * is shown and works without a key; what is said about sharing follows the
 * instance.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import api from '../../src/api'
import ConnectorChannelPanel from '../../src/components/ConnectorChannelPanel.vue'

const U = '/api/agents/atlas/connector'
const MAIN = 'https://trinity.example.com/mcp'
const HELP = 'Off: nobody can use this agent through its connector, signed in or with a connector key.'
const HELP_PLAIN = 'Off: nobody can use this agent through its connector.'
const KEY = 'For scripts and tools that cannot sign in.'
const REPLACED = 'Email sign-in inside the chat is being replaced by "Share this address".'
const SNIPPET = { client: 'claude-code', label: 'Claude Code', content: 'claude mcp add x', note: '' }

const state = (over = {}) => ({
  agent_name: 'atlas', enabled: false, has_key: false, key_prefix: null, mcp_url: MAIN,
  inline_auth_available: false, keyless_snippets: [], external_access: { enabled: true, source: 'settings' },
  sign_in: { addresses: [MAIN], readable: true, opens_browser: true }, ...over,
})

let server
const wrappers = []
async function open(over, props = {}) {
  server = state(over)
  vi.spyOn(api, 'get').mockImplementation(async () => ({ data: { ...server } }))
  const w = mount(ConnectorChannelPanel, {
    props: { agentName: 'atlas', ...props }, global: { stubs: { ExposedToolsPanel: { template: '<div data-testid="playbooks" />' } } },
  })
  wrappers.push(w)
  await flushPromises()
  return w
}
const toggle = (w) => w.get('[role="switch"]')
const button = (w, name) => w.findAll('button').find((b) => b.text() === name)
const has = (w, id) => w.find(`[data-testid="${id}"]`).exists()

describe('ConnectorChannelPanel', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.restoreAllMocks()
  })
  afterEach(() => wrappers.splice(0).forEach((w) => w.unmount()))

  it('speaks of signing in only where a person can', async () => {
    const none = await open({ sign_in: null })
    expect(none.text()).toContain(HELP_PLAIN)
    expect(none.text()).not.toContain('signed in or with a connector key')
    expect(none.text()).not.toContain(KEY)
    expect(has(none, 'connector-key-visitor-note'), 'who a key is stays said').toBe(true)
    for (const over of [{}, { sign_in: { addresses: [], readable: true, opens_browser: false } }, { sign_in: null, inline_auth_available: true }]) {
      const w = await open(over)
      expect(w.text()).toContain(HELP)
      expect(w.text()).toContain(KEY)
    }
  })

  it('can be switched on without a key, and off again', async () => {
    const w = await open()
    expect(w.text()).toContain('Connector on')
    expect(w.text()).toContain(HELP)
    expect(toggle(w).attributes('aria-checked')).toBe('false')
    expect(has(w, 'playbooks'), 'skills can be limited before it is switched on').toBe(true)
    const put = vi.spyOn(api, 'put').mockImplementation(async (_u, body) => ({ data: { ...server, ...body } }))
    await toggle(w).trigger('click')
    await flushPromises()
    expect(put).toHaveBeenLastCalledWith(U, { enabled: true })
    expect(toggle(w).attributes('aria-checked')).toBe('true')
    await toggle(w).trigger('click')
    await flushPromises()
    expect(put).toHaveBeenLastCalledWith(U, { enabled: false })
  })

  it('a change that failed is said, and the switch shows what is true', async () => {
    const w = await open({ enabled: true })
    vi.spyOn(api, 'put').mockRejectedValue(new Error('x'))
    await toggle(w).trigger('click')
    await flushPromises()
    expect(toggle(w).attributes('aria-checked')).toBe('true')
    expect(w.text()).toContain('Failed to update connector')
  })

  it('one switch: the key row has none of its own', async () => {
    const w = await open({ has_key: true, enabled: true, key_prefix: 'trinity_mcp_ab' })
    expect(w.text()).toContain('trinity_mcp_ab')
    expect(button(w, 'Disable')).toBeUndefined()
    expect(button(w, 'Regenerate')).toBeDefined()
    expect(button(w, 'Revoke')).toBeDefined()
  })

  it.each([[false], [true]])('says who a key is for, key present: %s', async (has_key) => {
    const w = await open({ has_key, key_prefix: has_key ? 'trinity_mcp_ab' : null })
    expect(w.text()).toContain(KEY)
    expect(w.text()).not.toContain('Whoever holds a key')
    expect(w.text()).toContain('No agent credential reaches the client.')
    expect(w.text()).not.toContain('Only a scoped, revocable key')
    expect(w.get('[data-testid="connector-key-visitor-note"]').text()).toContain('Channel and public visitors may run commands')
  })

  it('shares the address where sign-in exists, and says nothing about it elsewhere', async () => {
    expect((await open()).get('[data-testid="share-address-value"]').text()).toBe(MAIN)
    expect(has(await open({ sign_in: null }), 'share-address')).toBe(false)
    expect((await open({ external_access: { enabled: false } })).text()).toContain('Sign-in is off because external MCP access is off.')
  })

  describe('after the key is revoked', () => {
    async function revoke(over) {
      const w = await open({ has_key: true, enabled: true, key_prefix: 'k', ...over })
      vi.spyOn(api, 'delete').mockImplementation(async () => { server.has_key = false; return { data: {} } })
      await button(w, 'Revoke').trigger('click')
      await flushPromises()
      return w.text()
    }
    it('says that the connector is still on, and who can use it', async () => {
      expect(await revoke()).toContain('Connector key revoked. The connector is still on: people this agent is shared with can sign in.')
    })
    it.each([[{ sign_in: null }], [{ sign_in: { addresses: [], readable: true, opens_browser: false } }]])('without sign-in it names nobody: %j', async (over) => {
      const said = await revoke(over)
      expect(said).toContain('Connector key revoked. The connector is still on.')
      expect(said).not.toContain('can sign in')
    })
    it.each([['opencode'], ['gemini-cli'], ['codex']])('on %s names only the owner and admins', async (runtime) => {
      const w = await open({ has_key: true, enabled: true, key_prefix: 'k' }, { runtime })
      vi.spyOn(api, 'delete').mockImplementation(async () => { server.has_key = false; return { data: {} } })
      await button(w, 'Revoke').trigger('click')
      await flushPromises()
      expect(w.text()).toContain('Connector key revoked. The connector is still on: you and admins can sign in.')
      expect(w.text()).not.toContain('people this agent is shared with can sign in')
    })
    it('passes the runtime to the address it shares', async () => {
      const w = await open({}, { runtime: 'codex' })
      expect(w.get('[data-testid="share-address"]').text()).toContain('a share alone is not enough')
    })
    it('and nothing more when it is off', async () => {
      const said = await revoke({ enabled: false })
      expect(said).toContain('Connector key revoked.')
      expect(said).not.toContain('still on')
    })
  })

  describe('the email sign-in inside the chat', () => {
    const inline = { inline_auth_available: true, keyless_snippets: [SNIPPET] }
    it('is said to be replaced only where its replacement exists', async () => {
      expect((await open({ ...inline, sign_in: { addresses: [], readable: true, opens_browser: false } })).text()).toContain(REPLACED)
      const core = await open({ ...inline, sign_in: null })
      expect(core.text()).not.toContain(REPLACED)
      expect(button(core, 'Show setup')).toBeDefined()
    })
    it('has no setup to copy for an address that offers sign-in: it would open the browser instead', async () => {
      const w = await open({ ...inline, mcp_url: 'http://trinity.example.com:8080/mcp' })
      expect(w.text()).toContain(REPLACED)
      expect(button(w, 'Show setup')).toBeUndefined()
      const other = await open({ ...inline, sign_in: { addresses: [MAIN], readable: true, opens_browser: false } })
      expect(button(other, 'Show setup')).toBeDefined()
    })
    it('is absent when it is off', async () => {
      expect((await open()).text()).not.toContain('sign in by email')
    })
  })
  // An OpenCode agent refuses every conversation that comes through a
  // connector key, the owner's own included, so the panel says so before a key
  // is made and does not make one.
  describe('on an OpenCode agent', () => {
    const NOTE = 'Connector keys do not work on this agent: it runs on OpenCode, which refuses every conversation that comes through a key, yours included.'
    const SIGN_IN = 'You or an admin can still use it from an outside app by signing in there with your own account.'
    const OWN_KEY = 'You or an admin can still use it from an outside app with your own MCP API key, made under Settings › MCP Keys.'
    const note = (w) => w.find('[data-testid="connector-key-runtime-note"]')

    it('says so before a key is made, and does not make one', async () => {
      const w = await open({}, { runtime: 'opencode' })
      expect(note(w).text()).toBe(`${NOTE} ${SIGN_IN}`)
      const generate = button(w, 'Generate connector key')
      expect(generate.attributes('disabled')).toBeDefined()
      expect(generate.attributes('title')).toContain('Connector keys do not work on this agent')
      expect(generate.attributes('aria-describedby')).toBe(note(w).attributes('id'))
      const post = vi.spyOn(api, 'post')
      await generate.trigger('click')
      expect(post).not.toHaveBeenCalled()
      expect(has(w, 'connector-key-visitor-note'), 'a key that never runs has no visitor to describe').toBe(false)
      expect(w.text()).not.toContain('No connector key yet.')
      expect(w.text()).not.toContain(KEY)
    })

    it('a key made earlier can be revoked, not regenerated', async () => {
      const w = await open({ has_key: true, enabled: true, key_prefix: 'trinity_mcp_ab' }, { runtime: 'opencode' })
      expect(note(w).text()).toContain(NOTE)
      expect(button(w, 'Regenerate').attributes('disabled')).toBeDefined()
      expect(button(w, 'Revoke').attributes('disabled')).toBeUndefined()
    })

    it('names the own MCP API key where nobody can sign in', async () => {
      const w = await open({ sign_in: null }, { runtime: 'opencode' })
      expect(note(w).text()).toBe(`${NOTE} ${OWN_KEY}`)
    })

    it('leaves the connector switch and the address alone', async () => {
      const w = await open({}, { runtime: 'opencode' })
      expect(toggle(w).attributes('disabled')).toBeUndefined()
      expect(has(w, 'share-address')).toBe(true)
    })

    it.each([[''], ['claude-code'], ['gemini-cli'], ['codex']])('says nothing of it on runtime %j', async (runtime) => {
      const w = await open({}, { runtime })
      expect(note(w).exists()).toBe(false)
      expect(w.text()).not.toContain('OpenCode')
      expect(button(w, 'Generate connector key').attributes('disabled')).toBeUndefined()
      expect(has(w, 'connector-key-visitor-note')).toBe(true)
    })
  })
})
