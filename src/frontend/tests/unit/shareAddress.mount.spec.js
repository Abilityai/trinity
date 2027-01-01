// @vitest-environment jsdom
/**
 * abilityai/trinity-enterprise#1753: "Share this address" on the connector
 * panel, mounted in each of its states. What it says has to be true of the
 * instance: an owner hands this address to somebody.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ShareAddress from '../../src/components/connector/ShareAddress.vue'

const MAIN = 'https://trinity.example.com/mcp'
const SECOND = 'https://tunnel.example.com/mcp'
const BODY = 'People this agent is shared with can add this address in Claude and sign in with their own account. No key is needed.'
const OFF = 'Sign-in is off because external MCP access is off. An administrator can turn it on in Settings.'
const NO_HTTPS = 'Sign-in needs an https address. An administrator can set it in Settings, MCP Keys, MCP Server URL.'
const AWAY = 'Trinity is not answering right now. Try again in a minute.'

const show = (signIn, externalAccess = { enabled: true }, runtime) => mount(ShareAddress, { props: { signIn, externalAccess, runtime } })
const addresses = (w) => w.findAll('[data-testid="share-address-value"]').map((n) => n.text())

describe('ShareAddress', () => {
  let written
  beforeEach(() => {
    written = []
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true, value: { writeText: async (t) => void written.push(t) },
    })
  })
  afterEach(() => vi.useRealTimers())

  it('is absent in a build without a sign-in module', () => {
    const w = show(null)
    expect(w.text()).toBe('')
    expect(w.find('[data-testid="share-address"]').exists()).toBe(false)
  })

  it('shows one address without a label, and copies it', async () => {
    const w = show({ addresses: [MAIN], readable: true })
    expect(w.text()).toContain('Share this address')
    expect(w.text()).toContain(BODY)
    expect(addresses(w)).toEqual([MAIN])
    expect(w.text()).not.toMatch(/claude\.ai|VS Code/)
    const button = w.get('button')
    expect(button.attributes('aria-label')).toBe(`Copy ${MAIN}`)
    await button.trigger('click')
    await flushPromises()
    expect(written).toEqual([MAIN])
    expect(button.text()).toBe('Copied!')
  })

  it('says which app uses which address when there are two', async () => {
    const w = show({ addresses: [MAIN, SECOND], readable: true })
    const rows = w.findAll('[data-testid="share-address-row"]').map((r) => r.text())
    expect(rows[0]).toContain('Claude Code, VS Code, Cursor')
    expect(rows[0]).toContain(MAIN)
    expect(rows[1]).toContain('claude.ai')
    expect(rows[1]).toContain(SECOND)
    await w.findAll('button')[1].trigger('click')
    await flushPromises()
    expect(written).toEqual([SECOND])
  })

  it.each([
    ['external access is off', { addresses: [], readable: true }, { enabled: false }, OFF],
    ['no https address is known', { addresses: [], readable: true }, { enabled: true }, NO_HTTPS],
    ['the offer cannot be read', { addresses: [], readable: false }, { enabled: true }, AWAY],
    ['the offer cannot be read and access is off', { addresses: [], readable: false }, { enabled: false }, OFF],
  ])('%s: says why, and offers nothing to copy', (_name, signIn, access, words) => {
    const w = show(signIn, access)
    expect(w.text()).toContain(words)
    expect(w.text()).not.toContain(BODY)
    expect(addresses(w)).toEqual([])
    expect(w.find('button').exists()).toBe(false)
  })

  it('says when copying did not work', async () => {
    navigator.clipboard.writeText = async () => { throw new Error('no') }
    document.execCommand = () => false
    vi.spyOn(console, 'warn').mockImplementation(() => {})
    const w = show({ addresses: [MAIN], readable: true })
    await w.get('button').trigger('click')
    await flushPromises()
    expect(w.text()).toContain('Copy failed')
    expect(w.get('button').text()).toBe('Copy')
  })

  // On Gemini CLI, Codex and OpenCode a person the agent is only shared with is
  // refused before the turn starts; the owner and admins are not.
  describe('on a runtime that refuses a share alone', () => {
    const OWNERS = 'You and admins can add this address in Claude and sign in with your own account. No key is needed.'
    it.each([['opencode', 'OpenCode'], ['gemini-cli', 'Gemini CLI'], ['gemini', 'Gemini CLI'], ['codex', 'Codex']])('%s says who it works for', (runtime, label) => {
      const w = show({ addresses: [MAIN], readable: true }, { enabled: true }, runtime)
      expect(w.text()).toContain(OWNERS)
      expect(w.text()).toContain(`This agent runs on ${label}, where a share alone is not enough: people it is only shared with are refused.`)
      expect(w.text()).not.toContain(BODY)
      expect(addresses(w)).toEqual([MAIN])
    })
    it.each([[undefined], [''], ['claude-code'], ['claude']])('Claude Code (%j) keeps the sentence it had', (runtime) => {
      const w = show({ addresses: [MAIN], readable: true }, { enabled: true }, runtime)
      expect(w.text()).toContain(BODY)
      expect(w.text()).not.toContain('a share alone')
    })
    it('a reason there is no address still wins', () => {
      expect(show({ addresses: [MAIN], readable: true }, { enabled: false }, 'opencode').text()).toContain(OFF)
    })
  })
})
