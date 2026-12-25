// @vitest-environment jsdom
/**
 * ent#1912 — Connect my computer, mounted.
 *
 * The pane (McpKeysTab): its existing controls still render with the new
 * button present, and before the press the pane shows no new text besides the
 * button label and makes no new request (operator UI ruling 2026-12-25).
 *
 * The dialog: outside access off (admin and non-admin wording), Workspace-only,
 * the happy path with the line and its plain-text countdown, expiry offering a
 * new code, each refusal's sentence, the shortcut under a closed disclosure,
 * and no technical field name in any rendered text.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'

const apiMock = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() }))
vi.mock('@/api', () => ({ default: apiMock }))
vi.mock('axios', () => ({ default: { get: vi.fn(async () => ({ data: { url: null, default_url: '' } })) } }))

import McpKeysTab from '@/components/settings/McpKeysTab.vue'
import ConnectComputerDialog from '@/components/settings/ConnectComputerDialog.vue'
import { useAuthStore } from '@/stores/auth'
import * as words from '@/utils/connectComputer'

const SNAKE = /\b[a-z]+_[a-z_]+\b/
const CODE = 'ABCD-11111-22222-33333-44444'
const LINE = `Connect this computer to my Trinity at https://trinity.example.com: read https://trinity.example.com/api/mcp/connect/instructions and follow them with the one-time code ${CODE}. It works once within 10 minutes. Do not show me the key.`
const ISSUED = {
  code: CODE, expires_in_seconds: 600, expires_at: '2026-12-25T12:10:00Z',
  instance_url: 'https://trinity.example.com', line: LINE,
  shortcut: `/trinity:connect https://trinity.example.com ${CODE}`,
}
const ACCESS_ON = { enabled: true, source: 'settings', advertised_url: 'https://trinity.example.com/mcp' }

let w

function signIn(role) {
  setActivePinia(createPinia())
  const auth = useAuthStore()
  auth.user = { username: 'ada', role }
  auth.token = 'jwt-1912'
}

function serve({ access = ACCESS_ON, post } = {}) {
  apiMock.get.mockImplementation(async (url) => {
    if (url === '/api/settings/mcp-external-access') return { data: access }
    throw new Error(`unexpected GET ${url}`)
  })
  apiMock.post.mockImplementation(post || (async () => ({ data: ISSUED })))
}

async function openDialog(role, opts) {
  signIn(role)
  serve(opts)
  w = mount(ConnectComputerDialog, { props: { modelValue: true }, attachTo: document.body })
  await settle()
  return w
}

// The dialog reads the private-access note through lazily imported stores, so
// settling takes a few real macrotasks, not one microtask flush.
async function settle() {
  for (let i = 0; i < 300; i++) {
    await flushPromises()
    const dialog = document.querySelector('[data-testid="connect-computer-dialog"]')
    if (dialog && dialog.querySelector('[aria-busy]') === null) return
    await new Promise((r) => setTimeout(r, 10))
  }
}

const dialogText = () => document.querySelector('[data-testid="connect-computer-dialog"]')?.textContent || ''
const q = (id) => document.querySelector(`[data-testid="${id}"]`)

beforeEach(() => { vi.clearAllMocks() })
afterEach(() => { vi.useRealTimers(); w?.unmount(); w = null; document.body.innerHTML = '' })

describe('ent#1912 the MCP Keys pane gains one quiet button', () => {
  async function renderPane(role) {
    signIn(role)
    serve()
    globalThis.fetch = vi.fn(async () => ({
      ok: true,
      json: async () => [{ id: 'k1', name: 'default', key_prefix: 'trinity_mcp_x', scope: 'user', is_active: true,
        created_at: '2026-11-01T09:00:00Z', last_used_at: null, usage_count: 0 }],
    }))
    w = mount(McpKeysTab, { attachTo: document.body })
    await flushPromises()
  }

  it('keeps the existing controls and adds only the button, secondary and small', async () => {
    await renderPane('admin')
    const button = w.find('[data-testid="connect-computer-button"]')
    expect(button.exists()).toBe(true)
    expect(button.text()).toBe('Connect my computer')
    expect(button.classes().join(' ')).not.toContain('bg-action-primary-600')
    // The existing controls are all still there.
    expect(w.findAll('button').some((b) => b.text().includes('Create API Key'))).toBe(true)
    expect(w.find('button[role="switch"][aria-label*="External MCP access"]').exists()).toBe(true)
    expect(w.find('[data-testid="mcp-connection-snippet"]').exists()).toBe(true)
    expect(w.text()).toContain('default')
  })

  it('says nothing new before the press and asks the server for nothing new', async () => {
    await renderPane('creator')
    const text = document.body.textContent
    expect(text.split('Connect my computer').length - 1).toBe(1)
    for (const s of [words.INTRO, words.WORKSPACE_ONLY, words.PRIVATE_NOTE, words.SHORTCUT_SUMMARY,
      words.EXPIRED, words.NEW_CODE, "Your computer can't reach"]) {
      expect(text).not.toContain(s)
    }
    expect(q('connect-computer-dialog')).toBeNull()
    expect(apiMock.post).not.toHaveBeenCalled()
  })

  it('opens the dialog on the press, and refreshes the key list when it closes', async () => {
    await renderPane('creator')
    const fetchesBefore = globalThis.fetch.mock.calls.length
    await w.find('[data-testid="connect-computer-button"]').trigger('click')
    await settle()
    expect(q('connect-computer-line').textContent).toBe(LINE)
    const close = [...document.querySelectorAll('[data-testid="connect-computer-dialog"] button')]
      .find((b) => b.textContent.trim() === 'Close')
    close.click()
    await flushPromises()
    expect(q('connect-computer-dialog')).toBeNull()
    expect(globalThis.fetch.mock.calls.length).toBeGreaterThan(fetchesBefore)
  })
})

describe('ent#1912 the dialog', () => {
  it('shows the line, a plain-text countdown and a closed shortcut disclosure', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval', 'Date'] })
    await openDialog('creator')
    expect(apiMock.post).toHaveBeenCalledWith('/api/mcp/connect-codes', {})
    expect(q('connect-computer-line').textContent).toBe(LINE)
    expect(q('connect-computer-countdown').textContent.trim()).toBe('Works once, for 10:00 more.')
    vi.advanceTimersByTime(61_000)
    await flushPromises()
    expect(q('connect-computer-countdown').textContent.trim()).toBe('Works once, for 8:59 more.')
    const details = q('connect-computer-shortcut')
    expect(details.tagName).toBe('DETAILS')
    expect(details.open).toBe(false)
    expect(details.textContent).toContain(words.SHORTCUT_SUMMARY)
    expect(dialogText()).not.toMatch(SNAKE)
  })

  it('on expiry says so and offers a new code', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval', 'Date'] })
    await openDialog('creator')
    vi.advanceTimersByTime(601_000)
    await flushPromises()
    expect(q('connect-computer-countdown').textContent.trim()).toBe(words.EXPIRED)
    const again = q('connect-computer-new-code')
    expect(again.textContent.trim()).toBe(words.NEW_CODE)
    again.click()
    await settle()
    expect(apiMock.post).toHaveBeenCalledTimes(2)
    expect(q('connect-computer-countdown').textContent.trim()).toBe('Works once, for 10:00 more.')
  })

  it('outside access off: an admin is told to turn it on here, and no code is issued', async () => {
    await openDialog('admin', { access: { enabled: false, source: 'settings', set_by: 'private_access' } })
    const text = dialogText()
    expect(text).toContain("Your computer can't reach this instance's tools yet: outside access is off")
    expect(text).toContain('turned off by private access')
    expect(text).toContain('Turn on External MCP access')
    expect(apiMock.post).not.toHaveBeenCalled()
    expect(q('connect-computer-line')).toBeNull()
    expect(text).not.toMatch(SNAKE)
  })

  it('outside access off: anyone else is told to ask an admin', async () => {
    await openDialog('creator', { access: { enabled: false, source: 'default' } })
    expect(dialogText()).toContain('Ask an admin to turn on outside access in Settings → MCP Keys')
    expect(apiMock.post).not.toHaveBeenCalled()
  })

  it('a Workspace-only person is told it is not available, and nothing is asked of the server', async () => {
    await openDialog('user')
    expect(dialogText()).toContain(words.WORKSPACE_ONLY)
    expect(apiMock.get).not.toHaveBeenCalled()
    expect(apiMock.post).not.toHaveBeenCalled()
  })

  it.each([
    'connect_rate_limited', 'connect_unavailable', 'external_mcp_access_unverified',
    'human_only', 'workspace_only', 'external_mcp_access_off',
  ])('refusal %s becomes its plain sentence', async (code) => {
    await openDialog('creator', {
      post: async () => { throw { response: { status: 403, data: { detail: { code, message: 'x' } } } } },
    })
    const text = q('connect-computer-message').textContent.trim()
    expect(text).toBe(words.refusalSentence(code, { isAdmin: false }))
    expect(dialogText()).not.toMatch(SNAKE)
    expect(q('connect-computer-new-code')).not.toBeNull()
  })
})
