// @vitest-environment jsdom
/**
 * Settings › Guardrails › Kept for the owner (trinity-enterprise#1636), MOUNTED
 * over the REAL agents store: only the HTTP client is replaced, so what each
 * button sends is read as the backend receives it.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const http = vi.hoisted(() => {
  const state = { calls: [], answer: null, fail: null }
  const send = (verb) => async (url, body) => {
    state.calls.push(verb === 'PUT' ? [verb, url, body] : [verb, url])
    if (state.fail?.verb === verb) { const f = state.fail; state.fail = null; throw f.error }
    return { data: typeof state.answer === 'function' ? state.answer(verb, url, body) : state.answer }
  }
  const client = {
    get: send('GET'), put: send('PUT'), delete: send('DELETE'), post: send('POST'),
    defaults: { headers: { common: {} } },
    interceptors: { request: { use() {} }, response: { use() {} } },
  }
  client.create = () => client
  return { state, client }
})
vi.mock('axios', () => ({ default: http.client }))
vi.mock('../../src/api', () => ({ default: http.client }))

import DeniedAccessSection from '../../src/components/agent-settings/DeniedAccessSection.vue'
import GuardrailsPane from '../../src/components/agent-settings/GuardrailsPane.vue'
import { useAgentRestartStore } from '../../src/stores/agentRestart'
import { useEnterpriseStore } from '../../src/stores/enterprise'

const URL = '/api/agents/scout/denied-access'
const LIMIT = 'This blocks commands that name a listed path or tool; a determined shell user can get around it. '
  + "Give the agent read-only vendor keys, and no Trinity user key other than the agent's own."

function view(paths = [], tools = [], extra = {}) {
  return {
    agent_name: 'scout', seq: 3, readable: true, running: true, supported: true, applied: true,
    restart_required: false, runtime: 'claude-code', holds_turns: true, stopped_schedules: [],
    paths: paths.map((path) => ({ path, found: true })), tools, ...extra,
  }
}

let wrapper
let notify
beforeEach(() => {
  setActivePinia(createPinia())
  Object.assign(http.state, { calls: [], answer: view(), fail: null })
  notify = vi.fn()
})
afterEach(() => wrapper?.unmount())

async function mountIt(props = {}) {
  wrapper = mount(DeniedAccessSection, {
    props: { agentName: 'scout', offered: true, notify, ...props }, attachTo: document.body,
  })
  await flushPromises()
}
const find = (id) => document.body.querySelector(`[data-testid="${id}"]`)
const findAll = (id) => [...document.body.querySelectorAll(`[data-testid="${id}"]`)]
const words = (el) => el?.textContent.replace(/\s+/g, ' ').trim()
const click = async (el) => { el.click(); await flushPromises() }
const confirmButton = () => [...document.body.querySelectorAll('[role="dialog"] button, [role="alertdialog"] button')]
  .find((b) => b.textContent.trim() === 'Remove')

async function fill(name, kind = 'path') {
  await click(find('denied-access-add'))
  const select = find('denied-access-kind').matches('select') ? find('denied-access-kind') : find('denied-access-kind').querySelector('select')
  select.value = kind
  select.dispatchEvent(new Event('change'))
  const input = find('denied-access-name').matches('input') ? find('denied-access-name') : find('denied-access-name').querySelector('input')
  input.value = name
  input.dispatchEvent(new Event('input'))
  await flushPromises()
}

describe('the list', () => {
  it('says it is empty only after a read that succeeded', async () => {
    http.state.fail = { verb: 'GET', error: { response: { data: { detail: 'boom' } } } }
    await mountIt()
    expect(find('denied-access-failed')).not.toBeNull()
    expect(find('denied-access-empty')).toBeNull()
    expect(find('denied-access-add').disabled).toBe(true)
    await click(find('denied-access-failed').querySelector('button'))
    expect(find('denied-access-empty')).not.toBeNull()
  })

  it('states the limit word for word', async () => {
    await mountIt()
    expect(words(find('denied-access-limit'))).toBe(LIMIT)
  })

  it.each([
    ['active', {}, 'Active'],
    ['not in the container', { applied: false, restart_required: true }, 'Not applied in chats yet'],
    ['stopped', { running: false, applied: null }, 'Applies when the agent starts'],
  ])('an entry says where it stands: %s', async (_case, extra, badge) => {
    http.state.answer = view(['ledger'], ['WebFetch'], extra)
    await mountIt()
    const rows = findAll('denied-access-entry').map(words)
    expect(rows).toHaveLength(2)
    expect(rows[0]).toContain('ledger')
    expect(rows[1]).toContain('WebFetch')
    for (const row of rows) expect(row).toContain(badge)
  })

  it('says when a path is not there, and when the image does not know the list', async () => {
    http.state.answer = view([], [], { paths: [{ path: 'gone.txt', found: false }], supported: false, applied: false })
    await mountIt()
    expect(words(find('denied-access-entry'))).toContain('Not in the agent now')
    expect(words(find('denied-access-image-note'))).toContain('not held to it')
  })

  it('reports the restart a save waits for', async () => {
    http.state.answer = view(['ledger'], [], { applied: false, restart_required: true })
    await mountIt()
    const restart = useAgentRestartStore()
    expect(JSON.stringify(restart.$state)).toContain('denied-access')
  })
})

describe('changing it', () => {
  it('sends the whole list with the new entry and the counter it read', async () => {
    http.state.answer = view(['ledger'], ['WebFetch'])
    await mountIt()
    await fill(' notes.txt ')
    await click(find('denied-access-save'))
    expect(http.state.calls.at(-1)).toEqual(['PUT', URL, { paths: ['ledger', 'notes.txt'], tools: ['WebFetch'], seq: 3 }])
    await fill('mcp__crm', 'tool')
    await click(find('denied-access-save'))
    expect(http.state.calls.at(-1)[2]).toEqual({ paths: ['ledger'], tools: ['WebFetch', 'mcp__crm'], seq: 3 })
    expect(notify).toHaveBeenCalledTimes(2)
  })

  it('keeps a refusal beside the form, and reads the list again when it changed elsewhere', async () => {
    await mountIt()
    await fill('notes.txt')
    http.state.fail = { verb: 'PUT', error: { response: { data: { detail: { code: 'denied_access_changed', message: 'Changed.' } } } } }
    await click(find('denied-access-save'))
    expect(words(find('denied-access-save-error'))).toContain('Changed.')
    expect(http.state.calls.map((c) => c[0])).toEqual(['GET', 'PUT', 'GET'])
    expect(notify).not.toHaveBeenCalled()
    // The same form can be sent again.
    expect(find('denied-access-cancel').disabled).toBe(false)
    http.state.fail = null
    await click(find('denied-access-save'))
    expect(http.state.calls.map((c) => c[0])).toEqual(['GET', 'PUT', 'GET', 'PUT'])
  })

  it('removes one entry only on confirm', async () => {
    http.state.answer = view(['ledger', 'notes.txt'], [])
    await mountIt()
    await click(findAll('denied-access-remove')[0])
    expect(http.state.calls).toHaveLength(1)
    await click(confirmButton())
    expect(http.state.calls.at(-1)).toEqual(['PUT', URL, { paths: ['notes.txt'], tools: [], seq: 3 }])
  })

  it('a list nobody can read is removed whole', async () => {
    http.state.answer = view([], [], { readable: false, applied: false })
    await mountIt()
    expect(find('denied-access-empty')).toBeNull()
    expect(find('denied-access-add').disabled).toBe(true)
    await click(find('denied-access-clear'))
    await click(confirmButton())
    expect(http.state.calls.at(-1)).toEqual(['DELETE', URL])
  })
})

describe('a runtime that cannot hold one turn to the list', () => {
  const codex = (paths) => view(paths, [], { runtime: 'codex', holds_turns: false, stopped_schedules: ['Weekly digest'] })

  it('asks before the first entry, with the schedules that stop', async () => {
    http.state.answer = codex([])
    await mountIt()
    expect(find('denied-access-runtime-note')).toBeNull()
    await fill('ledger')
    expect(words(find('denied-access-stops'))).toBe('On Codex, only you and admins can use this agent while this list '
      + 'has entries. These schedules stop too: Weekly digest.')
    expect(words(find('denied-access-save'))).toBe('Keep it and stop those messages')
  })

  it('says so while there is a list, and does not ask again', async () => {
    http.state.answer = codex(['ledger'])
    await mountIt()
    expect(words(find('denied-access-runtime-note'))).toContain('On Codex, only you and admins')
    expect(words(find('denied-access-entry'))).not.toContain('Active')
    await fill('notes.txt')
    expect(find('denied-access-stops')).toBeNull()
  })
})

describe('where the setting is not offered', () => {
  it('shows a stored list and removes it through the route that is always there', async () => {
    http.state.answer = (verb) => (verb === 'GET' ? { denied_access: { active: true, entries: 3 } } : view())
    await mountIt({ offered: false })
    expect(http.state.calls).toEqual([['GET', '/api/agents/scout/tool-access']])
    expect(words(find('denied-access-active'))).toBe('A list is active (3 entries).')
    expect(find('denied-access-add')).toBeNull()
    await click(find('denied-access-clear'))
    await click(confirmButton())
    expect(http.state.calls.at(-1)).toEqual(['DELETE', URL])
    expect(find('denied-access')).toBeNull()
  })

  it('renders nothing with no list', async () => {
    http.state.answer = { denied_access: { active: false, entries: 0 } }
    await mountIt({ offered: false })
    expect(wrapper.text()).toBe('')
  })
})

describe('in the Guardrails pane', () => {
  async function pane(features, props = {}) {
    useEnterpriseStore().enterpriseFeatures = features
    http.state.answer = { guardrails: {} }
    wrapper = mount(GuardrailsPane, {
      props: { agentName: 'scout', runtime: 'claude-code', ...props },
      global: { stubs: {
        ToolAccessSection: true, SelfChangePermissionsPanel: true, CrossModelValidationPanel: true,
        AllowedCommandsSection: true, DeniedAccessSection: true, ReliabilityPanel: true, RetrievalMemoryToggle: true,
        RetrievalMemorySearch: true, PersonMemorySection: true, GuardrailEventsSection: true,
      } },
    })
    await flushPromises()
    return wrapper.findComponent(DeniedAccessSection)
  }

  it.each([[['denied_access'], true], [['allowed_commands'], false]])('features %s: offered %s', async (features, offered) => {
    expect((await pane(features)).props()).toMatchObject({ agentName: 'scout', offered })
  })
  it('is absent on the system agent', async () => {
    expect((await pane(['denied_access'], { isSystem: true })).exists()).toBe(false)
  })
})
