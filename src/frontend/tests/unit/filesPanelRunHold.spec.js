// @vitest-environment jsdom
/**
 * trinity-enterprise#1579 — a person below the owner tier learns why a file is
 * held.
 *
 * When an agent's home is held as a whole (its text names a script directly in
 * the home, or Trinity cannot tell which files it runs), the list answer
 * carries `run_hold: { cause, message }`. The note under a held file then says
 * the share's limit AND that reason, so the person knows what the owner has to
 * change. Mounted, not grepped (#2918).
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const listAgentFiles = vi.fn()
const getFilePreviewBlob = vi.fn()

vi.mock('../../src/stores/agents', () => ({
  useAgentsStore: () => ({
    listAgentFiles,
    getFilePreviewBlob,
    deleteAgentFile: vi.fn(),
    updateAgentFile: vi.fn(),
    createAgentFolder: vi.fn(),
  }),
}))

// eslint-disable-next-line import/first
import FilesPanel from '../../src/components/FilesPanel.vue'

const REASON = 'This agent runs a script that lies directly in its home folder, so every file there counts as one it runs.'
const SHARE = "A share covers the agent's files except credentials, runtime config, its instructions, its scripts folder and the other files it runs."

const tree = [
  { name: 'notes.md', path: 'notes/notes.md', type: 'file', size: 10, restricted: ['write', 'delete'] },
  { name: 'free.md', path: 'free.md', type: 'file', size: 10 },
]

async function mountWith(answer) {
  listAgentFiles.mockResolvedValue({ tree, hidden_withheld: true, ...answer })
  getFilePreviewBlob.mockResolvedValue({ url: 'blob:x', type: 'text', mime: 'text/plain' })
  const wrapper = mount(FilesPanel, {
    props: { agentName: 'acme', agentStatus: 'running' },
    global: { stubs: { FilePreview: true } },
  })
  await flushPromises()
  return wrapper
}

async function select(wrapper, name) {
  const row = wrapper.findAll('div.cursor-pointer').find((r) => r.text().includes(name))
  await row.trigger('click')
  await flushPromises()
}

beforeEach(() => {
  setActivePinia(createPinia())
  listAgentFiles.mockReset()
  getFilePreviewBlob.mockReset()
  localStorage.clear()
})

describe('ent#1579 the Files tab says why the home is held', () => {
  it('below the owner tier, a held file names the reason the home is held', async () => {
    const w = await mountWith({ tier: 'share', run_hold: { cause: 'home_script', message: REASON } })
    await select(w, 'notes.md')
    expect(w.text()).toContain(SHARE)
    expect(w.text()).toContain(REASON)
  })

  it('with no reason in the answer, the note is the share sentence alone', async () => {
    const w = await mountWith({ tier: 'share', run_hold: null })
    await select(w, 'notes.md')
    expect(w.text()).toContain(SHARE)
    expect(w.text()).not.toContain(REASON)
  })

  it('a file that is not held shows no reason', async () => {
    const w = await mountWith({ tier: 'share', run_hold: { cause: 'home_script', message: REASON } })
    await select(w, 'free.md')
    expect(w.text()).not.toContain(REASON)
  })

  it('a refusal held by an allowed command keeps that sentence alone', async () => {
    const locked = { name: 'run.sh', path: 'tools/run.sh', type: 'file', size: 1, restricted: ['write', 'delete'],
      restricted_rule: 'allowed_command_folder' }
    listAgentFiles.mockResolvedValue({ tree: [locked], tier: 'share', hidden_withheld: true,
      run_hold: { cause: 'home_script', message: REASON } })
    getFilePreviewBlob.mockResolvedValue({ url: 'blob:x', type: 'text', mime: 'text/plain' })
    const w = mount(FilesPanel, { props: { agentName: 'acme', agentStatus: 'running' }, global: { stubs: { FilePreview: true } } })
    await flushPromises()
    await select(w, 'run.sh')
    expect(w.text()).not.toContain(REASON)
  })
})
