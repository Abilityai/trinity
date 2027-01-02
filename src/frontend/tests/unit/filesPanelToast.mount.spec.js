// @vitest-environment jsdom
/**
 * #5578 — the Files tab's message floats over the file list and the open
 * file's own text, so its ground hides them in both themes, for a completed
 * verb and for a failed one.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { AA_NORMAL } from './helpers/contrast.js'
import { paintedToast } from './helpers/paintedToast.js'

const createAgentFolder = vi.fn()
vi.mock('../../src/stores/agents', () => ({
  useAgentsStore: () => ({
    listAgentFiles: vi.fn(async () => ({ tree: [] })),
    createAgentFolder,
  }),
}))

import FilesPanel from '../../src/components/FilesPanel.vue'

let wrapper
beforeEach(() => setActivePinia(createPinia()))
afterEach(() => wrapper?.unmount())

async function createFolder() {
  wrapper = mount(FilesPanel, { props: { agentName: 'acme', agentStatus: 'running' } })
  await flushPromises()
  await wrapper.find('button[title^="New folder"]').trigger('click')
  await wrapper.find('input[type="text"]:not([placeholder="Search files..."])').setValue('reports')
  await wrapper.findAll('button').find((b) => b.text() === 'Create').trigger('click')
  await flushPromises()
}
const toast = (text) => wrapper.findAll('.fixed').filter((d) => d.text().includes(text)).at(-1)

describe('the Files message hides the page under it', () => {
  it.each(['light', 'dark'])('%s: a completed verb', async (theme) => {
    createAgentFolder.mockResolvedValue({})
    await createFolder()
    const painted = await paintedToast(toast('Created reports').element, theme)
    expect(painted.alpha).toBe(1)
    expect(painted.contrast).toBeGreaterThanOrEqual(AA_NORMAL)
  })

  it.each(['light', 'dark'])('%s: a failed one, which stays until dismissed', async (theme) => {
    createAgentFolder.mockRejectedValue(new Error('no space left'))
    await createFolder()
    const painted = await paintedToast(toast('Failed to create folder').element, theme)
    expect(painted.alpha).toBe(1)
    expect(painted.contrast).toBeGreaterThanOrEqual(AA_NORMAL)
    await wrapper.find('[aria-label="Dismiss notification"]').trigger('click')
    expect(wrapper.text()).not.toContain('Failed to create folder')
  })
})
