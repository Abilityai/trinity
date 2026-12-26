// @vitest-environment jsdom
/**
 * AVATAR-004 — "Upload image" in the avatar modal (the one modal both the
 * agent header and Settings › General › Identity › Avatar open).
 *
 * Pinned by mounting the component:
 *   - choosing a PNG / JPEG / WebP sends ONE multipart PUT to
 *     /api/agents/{name}/avatar with the file under `file`, then emits
 *     `updated` and `close` — the same refresh Generate triggers;
 *   - a file over 2 MB, or of another type, is named in the modal and never
 *     sent (the server re-checks; this only saves the round trip);
 *   - a server refusal shows the server's own detail and keeps the modal open.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'

const backend = vi.hoisted(() => {
  const state = { puts: [], fail: null }
  const client = {
    get: async () => ({ data: {} }),
    post: async () => ({ data: {} }),
    delete: async () => ({ data: {} }),
    put: async (url, body) => {
      state.puts.push({ url: String(url), body })
      if (state.fail) throw state.fail
      return { data: { agent_name: 'owl', updated_at: 't1' } }
    },
  }
  return { state, client }
})

vi.mock('@/api', () => ({ default: backend.client }))

import AvatarGenerateModal from '../../src/components/AvatarGenerateModal.vue'

function mountModal() {
  return mount(AvatarGenerateModal, {
    props: { show: true, agentName: 'owl', currentAvatarUrl: null },
    global: { stubs: { AgentAvatar: true } },
  })
}

async function choose(wrapper, file) {
  const input = wrapper.get('[data-testid="avatar-upload-input"]')
  Object.defineProperty(input.element, 'files', { value: [file], configurable: true })
  await input.trigger('change')
  await flushPromises()
}

function fileOf(name, type, size) {
  const f = new File([new Uint8Array(Math.min(size, 16))], name, { type })
  if (size > 16) Object.defineProperty(f, 'size', { value: size })
  return f
}

describe('AvatarGenerateModal — upload (AVATAR-004)', () => {
  beforeEach(() => {
    backend.state.puts = []
    backend.state.fail = null
  })

  it('offers an Upload image button that opens the file picker', async () => {
    const wrapper = mountModal()
    const button = wrapper.get('[data-testid="avatar-upload-button"]')
    expect(button.text()).toContain('Upload image')
    const input = wrapper.get('[data-testid="avatar-upload-input"]')
    expect(input.attributes('accept')).toBe('image/png,image/jpeg,image/webp')
    const click = vi.spyOn(input.element, 'click')
    await button.trigger('click')
    expect(click).toHaveBeenCalledOnce()
  })

  it.each([
    ['logo.png', 'image/png'],
    ['logo.jpg', 'image/jpeg'],
    ['logo.webp', 'image/webp'],
  ])('sends %s as one multipart PUT and refreshes', async (name, type) => {
    const wrapper = mountModal()
    const file = fileOf(name, type, 1024)
    await choose(wrapper, file)
    expect(backend.state.puts).toHaveLength(1)
    const { url, body } = backend.state.puts[0]
    expect(url).toBe('/api/agents/owl/avatar')
    expect(body).toBeInstanceOf(FormData)
    expect(body.get('file')).toBe(file)
    expect(wrapper.emitted('updated')).toHaveLength(1)
    expect(wrapper.emitted('close')).toHaveLength(1)
  })

  it('names an oversized file and does not send it', async () => {
    const wrapper = mountModal()
    await choose(wrapper, fileOf('huge.png', 'image/png', 2 * 1024 * 1024 + 1))
    expect(backend.state.puts).toHaveLength(0)
    expect(wrapper.get('[data-testid="avatar-modal-error"]').text()).toContain('larger than 2 MB')
    expect(wrapper.emitted('updated')).toBeUndefined()
  })

  it('names a file of another type and does not send it', async () => {
    const wrapper = mountModal()
    await choose(wrapper, fileOf('anim.gif', 'image/gif', 1024))
    expect(backend.state.puts).toHaveLength(0)
    expect(wrapper.get('[data-testid="avatar-modal-error"]').text()).toContain('not a PNG, JPEG or WebP')
  })

  it("shows the server's refusal and stays open", async () => {
    backend.state.fail = { response: { status: 413, data: { detail: 'Image dimensions are too large (max 4096x4096)' } } }
    const wrapper = mountModal()
    await choose(wrapper, fileOf('big.png', 'image/png', 1024))
    expect(backend.state.puts).toHaveLength(1)
    expect(wrapper.get('[data-testid="avatar-modal-error"]').text()).toBe('Image dimensions are too large (max 4096x4096)')
    expect(wrapper.emitted('close')).toBeUndefined()
  })
})
