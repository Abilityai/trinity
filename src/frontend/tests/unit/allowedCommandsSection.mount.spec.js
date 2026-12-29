// @vitest-environment jsdom
/**
 * Settings › Guardrails › Commands for everyone, MOUNTED (trinity-enterprise#1637):
 *
 *   - one footprint, four faces: a skeleton until the first read lands,
 *     LoadFailed for a failed first read, the empty copy only after a read
 *     that succeeded with no commands, the list otherwise;
 *   - each row shows the command as it is typed, its state as the running
 *     agent sees it, and whose folder it is;
 *   - "Allow a command" sends the WHOLE list with the new entry last, and a
 *     refusal the backend names stays in the dialog next to the form;
 *   - Remove asks first, restates the consequence, and sends the list without
 *     that entry only on confirm;
 *   - a save the running agent did not take reports the restart it waits for;
 *   - a runtime that does not run the turn guard (no guardrail hooks, or
 *     OpenCode, whose bridge leaves it out), and an image from before the check,
 *     each say that the list has no effect there.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const store = vi.hoisted(() => ({
  getAllowedCommands: vi.fn(),
  setAllowedCommands: vi.fn(),
}))
vi.mock('../../src/stores/agents', () => ({ useAgentsStore: () => store }))

import AllowedCommandsSection from '../../src/components/agent-settings/AllowedCommandsSection.vue'
import { useAgentRestartStore } from '../../src/stores/agentRestart'

const PLAIN = { program: 'resources/search/run.sh', script: null, options: [] }
const INTERP = { program: 'venv/bin/python', script: 'tools/search.py', options: ['--json'] }

function view(entries = [], extra = {}) {
  return {
    agent_name: 'scout', seq: entries.length, revision: entries.length ? 'abc' : null,
    running: true, supported: true, applied: true, restart_required: false,
    limits: { max_entries: 20, max_path_len: 256, max_options: 8, max_option_len: 64 },
    entries: entries.map((e) => ({ state: 'ok', folders: [], ...e })),
    ...extra,
  }
}
const row = (entry, state = 'ok', folders = ['resources/search/']) => ({ ...entry, state, folders })

let wrapper
let notify

beforeEach(() => {
  setActivePinia(createPinia())
  vi.clearAllMocks()
  notify = vi.fn()
  store.getAllowedCommands.mockResolvedValue(view())
})
afterEach(() => wrapper?.unmount())

async function mountIt(props = {}) {
  wrapper = mount(AllowedCommandsSection, {
    props: { agentName: 'scout', runtime: 'claude-code', notify, ...props }, attachTo: document.body,
  })
  await flushPromises()
  return wrapper
}

const find = (id) => document.body.querySelector(`[data-testid="${id}"]`)
const findAll = (id) => [...document.body.querySelectorAll(`[data-testid="${id}"]`)]
const text = (id) => find(id)?.textContent.replace(/\s+/g, ' ').trim()

async function fill(id, value) {
  const el = find(id)                      // BaseInput puts the test id on the control itself
  const input = el.matches('input') ? el : el.querySelector('input')
  input.value = value
  input.dispatchEvent(new Event('input'))
  await flushPromises()
}

async function openDialog() {
  find('allowed-commands-add').click()
  await flushPromises()
}

describe('the four faces', () => {
  it('shows a skeleton until the first read lands, then the empty copy', async () => {
    let land
    store.getAllowedCommands.mockReturnValue(new Promise((resolve) => { land = resolve }))
    await mountIt()
    expect(find('allowed-commands-loading')).not.toBeNull()
    expect(find('allowed-commands-empty')).toBeNull()
    land(view())
    await flushPromises()
    expect(find('allowed-commands-loading')).toBeNull()
    expect(text('allowed-commands-empty')).toBe(
      'No commands yet. People who cannot run commands on this agent get answers without them.')
  })

  it('a failed first read is a failure with a retry, never the empty copy', async () => {
    store.getAllowedCommands.mockRejectedValueOnce({ response: { data: { detail: 'boom' } } })
    await mountIt()
    expect(find('allowed-commands-failed')).not.toBeNull()
    expect(find('allowed-commands-empty')).toBeNull()
    expect(find('allowed-commands-add').disabled).toBe(true)
    store.getAllowedCommands.mockResolvedValueOnce(view([row(PLAIN)]))
    find('allowed-commands-failed').querySelector('button').click()
    await flushPromises()
    expect(findAll('allowed-commands-entry')).toHaveLength(1)
  })

  it('says what the section is for', async () => {
    await mountIt()
    expect(wrapper.text()).toContain('Commands for everyone')
    expect(wrapper.text()).toContain(
      'Commands this agent may run in every conversation, also for shared people, Workspace clients and visitors who otherwise run none.')
  })
})

describe('the list', () => {
  it('shows each command as it is typed, its state, and whose folder it is', async () => {
    store.getAllowedCommands.mockResolvedValue(view([
      row(PLAIN), row(INTERP, 'missing', ['tools/', 'venv/']),
    ]))
    await mountIt()
    const rows = findAll('allowed-commands-entry').map((el) => el.textContent.replace(/\s+/g, ' ').trim())
    expect(rows[0]).toContain('resources/search/run.sh')
    expect(rows[0]).toContain('Active')
    expect(rows[0]).toContain('Only the owner changes files in resources/search/')
    expect(rows[1]).toContain('venv/bin/python tools/search.py --json')
    expect(rows[1]).toContain('File not found in the agent')
    expect(rows[1]).toContain('Only the owner changes files in tools/ and venv/')
  })

  it.each([
    ['shared_folder', 'Cannot be used: its folder can be changed from outside'],
    ['writable_outside_home', 'Cannot be used: its folder can be changed from outside'],
    ['needs_script', 'Cannot be used: it is a shell or an interpreter with no script'],
    ['launcher', 'Cannot be used: it starts other programs'],
    ['config_first', 'Cannot be used: before its script starts, it reads files from a folder that is not locked'],
  ])('a %s entry says why it cannot run', async (state, words) => {
    store.getAllowedCommands.mockResolvedValue(view([row(PLAIN, state)]))
    await mountIt()
    expect(text('allowed-commands-entry')).toContain(words)
  })

  it('on a stopped agent every command applies when it starts', async () => {
    store.getAllowedCommands.mockResolvedValue(view([row(PLAIN, null)], { running: false, applied: null, supported: null }))
    await mountIt()
    expect(text('allowed-commands-entry')).toContain('Applies when the agent starts')
    expect(text('allowed-commands-entry')).not.toContain('Active')
  })

  it('a list the running agent does not hold reports the restart it waits for', async () => {
    store.getAllowedCommands.mockResolvedValue(view([row(PLAIN, null)], { applied: false, restart_required: true }))
    await mountIt()
    expect(text('allowed-commands-entry')).toContain('Applies when the agent starts')
    expect(useAgentRestartStore().pendingFor('scout').map((p) => p.key)).toContain('allowed-commands')
  })
})

describe('allowing a command', () => {
  it('sends the whole list with the new entry last and says when it applies', async () => {
    store.getAllowedCommands.mockResolvedValue(view([row(PLAIN)]))
    store.setAllowedCommands.mockResolvedValue(view([row(PLAIN), row(INTERP, 'ok', ['tools/', 'venv/'])]))
    await mountIt()
    await openDialog()
    expect(text('allowed-commands-warning')).toContain('This command will run for anyone who can talk to the agent.')
    expect(text('allowed-commands-warning')).toContain('the folder the command starts in')
    await fill('allowed-commands-program', ' venv/bin/python ')
    await fill('allowed-commands-script', 'tools/search.py')
    await fill('allowed-commands-options', '--json   --full')
    find('allowed-commands-save').click()
    await flushPromises()
    expect(store.setAllowedCommands).toHaveBeenCalledWith('scout', [
      PLAIN, { program: 'venv/bin/python', script: 'tools/search.py', options: ['--json', '--full'] },
    ], 1)                                                                  // the counter of the list that was changed
    expect(find('allowed-commands-program')).toBeNull()                    // the dialog closed
    expect(findAll('allowed-commands-entry')).toHaveLength(2)
    expect(notify).toHaveBeenCalledWith('Command allowed. It applies to the next command.', 'success')
  })

  it('an empty script and no options are sent as none', async () => {
    store.setAllowedCommands.mockResolvedValue(view([row(PLAIN)]))
    await mountIt()
    await openDialog()
    await fill('allowed-commands-program', 'resources/search/run.sh')
    find('allowed-commands-save').click()
    await flushPromises()
    expect(store.setAllowedCommands).toHaveBeenCalledWith('scout', [PLAIN], 0)
  })

  it('needs a program before it can be saved', async () => {
    await mountIt()
    await openDialog()
    expect(find('allowed-commands-save').disabled).toBe(true)
    await fill('allowed-commands-program', 'resources/search/run.sh')
    expect(find('allowed-commands-save').disabled).toBe(false)
  })

  it('a refusal the backend names stays in the dialog, and nothing is added', async () => {
    store.setAllowedCommands.mockRejectedValue({ response: { status: 422, data: { detail: {
      code: 'allowed_command_needs_script', index: 0,
      message: 'python runs any code it is given. Add the script it should run.',
    } } } })
    await mountIt()
    await openDialog()
    await fill('allowed-commands-program', 'venv/bin/python')
    find('allowed-commands-save').click()
    await flushPromises()
    expect(text('allowed-commands-save-error')).toContain('python runs any code it is given. Add the script it should run.')
    expect(find('allowed-commands-program')).not.toBeNull()
    expect(findAll('allowed-commands-entry')).toHaveLength(0)
    expect(notify).not.toHaveBeenCalled()
  })

  it('a save on a stopped agent says it applies at the next start', async () => {
    store.getAllowedCommands.mockResolvedValue(view([], { running: false, applied: null }))
    store.setAllowedCommands.mockResolvedValue(view([row(PLAIN, null)], { running: false, applied: null }))
    await mountIt()
    await openDialog()
    await fill('allowed-commands-program', 'resources/search/run.sh')
    find('allowed-commands-save').click()
    await flushPromises()
    expect(notify).toHaveBeenCalledWith('Saved. It applies when the agent starts.', 'success')
  })

  it('at the limit the button says so instead of opening the dialog', async () => {
    const many = Array.from({ length: 20 }, (_, i) => row({ ...PLAIN, program: `d${i}/run.sh` }))
    store.getAllowedCommands.mockResolvedValue(view(many))
    await mountIt()
    expect(find('allowed-commands-add').disabled).toBe(true)
    expect(wrapper.text()).toContain('At most 20 commands can be allowed.')
  })
})

describe('removing a command', () => {
  beforeEach(() => {
    store.getAllowedCommands.mockResolvedValue(view([row(PLAIN), row(INTERP, 'ok', ['tools/', 'venv/'])]))
  })

  it('asks first, restating the consequence, and sends nothing until confirmed', async () => {
    await mountIt()
    findAll('allowed-commands-remove')[0].click()
    await flushPromises()
    expect(text('confirm-dialog-message')).toBe(
      'Remove this command? People without command access can no longer run it. This applies to the next command.')
    expect(store.setAllowedCommands).not.toHaveBeenCalled()
    find('confirm-dialog-cancel').click()
    await flushPromises()
    expect(store.setAllowedCommands).not.toHaveBeenCalled()
    expect(findAll('allowed-commands-entry')).toHaveLength(2)
  })

  it('on confirm sends the list without that entry', async () => {
    store.setAllowedCommands.mockResolvedValue(view([row(INTERP, 'ok', ['tools/', 'venv/'])]))
    await mountIt()
    findAll('allowed-commands-remove')[0].click()
    await flushPromises()
    find('confirm-dialog-confirm').click()
    await flushPromises()
    expect(store.setAllowedCommands).toHaveBeenCalledWith('scout', [INTERP], 2)
    expect(findAll('allowed-commands-entry')).toHaveLength(1)
    expect(notify).toHaveBeenCalledWith('Command removed. This applies to the next command.', 'success')
  })

  it('a failed removal keeps the list and says why, next to it', async () => {
    store.setAllowedCommands.mockRejectedValue({ response: { status: 409, data: { detail: 'Another change was saved. Reload and try again.' } } })
    await mountIt()
    findAll('allowed-commands-remove')[1].click()
    await flushPromises()
    find('confirm-dialog-confirm').click()
    await flushPromises()
    expect(findAll('allowed-commands-entry')).toHaveLength(2)
    expect(text('allowed-commands-error')).toContain('Another change was saved. Reload and try again.')
  })
})

describe('where the list has no effect', () => {
  it.each([['gemini-cli', 'Gemini CLI'], ['codex', 'Codex'], ['opencode', 'OpenCode']])(
    'says so on %s', async (runtime, label) => {
      await mountIt({ runtime })
      expect(text('allowed-commands-runtime-note')).toBe(
        `This agent runs on ${label}. Conversations that cannot run commands are refused there, so this list has no effect.`)
    })

  it('says nothing of the kind on Claude Code', async () => {
    await mountIt()
    expect(find('allowed-commands-runtime-note')).toBeNull()
    expect(find('allowed-commands-image-note')).toBeNull()
  })

  it('says so on an image from before the check', async () => {
    store.getAllowedCommands.mockResolvedValue(view([row(PLAIN, null)], { supported: false, applied: false }))
    await mountIt()
    expect(text('allowed-commands-image-note')).toBe(
      "This agent's image does not check allowed commands yet. Update the image and restart the agent.")
  })
})

describe('answers that come late or not at all', () => {
  const later = () => { let done; const promise = new Promise((resolve) => { done = resolve }); return { promise, done } }

  it("drops an answer for an agent the page has left", async () => {
    const slow = later()
    store.getAllowedCommands.mockImplementation((name) => (
      name === 'scout' ? slow.promise : Promise.resolve(view([row(INTERP, 'ok', ['tools/'])], { agent_name: name }))))
    await mountIt()
    await wrapper.setProps({ agentName: 'ledger' })
    await flushPromises()
    expect(text('allowed-commands-entry')).toContain('venv/bin/python tools/search.py')
    slow.done(view([row(PLAIN)], { restart_required: true }))
    await flushPromises()
    expect(findAll('allowed-commands-entry')).toHaveLength(1)
    expect(text('allowed-commands-entry')).toContain('venv/bin/python tools/search.py')
    expect(useAgentRestartStore().pendingFor('ledger')).toEqual([])
  })

  it('drops a save that answers after the page moved to another agent', async () => {
    const slow = later()
    store.getAllowedCommands.mockImplementation((name) => Promise.resolve(
      name === 'scout' ? view([row(PLAIN)]) : view([], { agent_name: name })))
    store.setAllowedCommands.mockReturnValue(slow.promise)
    await mountIt()
    findAll('allowed-commands-remove')[0].click()
    await flushPromises()
    find('confirm-dialog-confirm').click()
    await wrapper.setProps({ agentName: 'ledger' })
    await flushPromises()
    slow.done(view([row(INTERP)]))
    await flushPromises()
    expect(findAll('allowed-commands-entry')).toHaveLength(0)
    expect(text('allowed-commands-empty')).toContain('No commands yet.')
    expect(notify).not.toHaveBeenCalled()
  })

  it('keeps the list and says so when a refresh after a restart fails', async () => {
    store.getAllowedCommands.mockResolvedValueOnce(view([row(PLAIN)]))
    await mountIt()
    store.getAllowedCommands.mockRejectedValueOnce(new Error('Network Error'))
    useAgentRestartStore().restarted('scout')
    await flushPromises()
    expect(findAll('allowed-commands-entry')).toHaveLength(1)
    expect(text('allowed-commands-error')).toBe("Couldn't refresh the allowed commands. This is the last list that loaded.")
    expect(find('allowed-commands-failed')).toBeNull()
  })

  it('after a list changed somewhere else shows what is stored now, with the reason', async () => {
    store.getAllowedCommands.mockResolvedValueOnce(view([row(PLAIN), row(INTERP)]))
    store.setAllowedCommands.mockRejectedValue({ response: { status: 409, data: { detail: {
      code: 'allowed_commands_changed',
      message: 'This list was changed somewhere else. It has been loaded again: check it and repeat your change.' } } } })
    await mountIt()
    store.getAllowedCommands.mockResolvedValueOnce(view([row(INTERP)], { seq: 5 }))
    findAll('allowed-commands-remove')[0].click()
    await flushPromises()
    find('confirm-dialog-confirm').click()
    await flushPromises()
    expect(store.getAllowedCommands).toHaveBeenCalledTimes(2)
    expect(findAll('allowed-commands-entry')).toHaveLength(1)
    expect(text('allowed-commands-entry')).toContain('venv/bin/python tools/search.py')
    expect(text('allowed-commands-error')).toContain('This list was changed somewhere else.')
  })

  it('a removal the running agent did not take says when it applies', async () => {
    store.getAllowedCommands.mockResolvedValueOnce(view([row(PLAIN), row(INTERP)]))
    store.setAllowedCommands.mockResolvedValue(view([row(INTERP, null)], { applied: false, restart_required: true }))
    await mountIt()
    findAll('allowed-commands-remove')[0].click()
    await flushPromises()
    find('confirm-dialog-confirm').click()
    await flushPromises()
    expect(notify).toHaveBeenCalledWith('Command removed. This applies when the agent restarts.', 'success')
    expect(useAgentRestartStore().pendingFor('scout')).toEqual([{ key: 'allowed-commands', label: 'Allowed commands' }])
  })
})
