// @vitest-environment jsdom
/**
 * #3530 — a file refused in the browser before any upload starts is not
 * stored on the sent message.
 *
 * #3265 made a sent message show what it carried, including a failed chip for
 * an upload that did not land. That rule is for an upload that was ATTEMPTED
 * and failed in flight. A file the composer refuses on its own (over the
 * 25 MiB limit, or empty) was never sent anywhere, and nothing was lost, so
 * there is no outcome for the message to record. The refusal is shown once on
 * the composer chip while it stands; the sent message carries only the files
 * that were actually attempted.
 *
 * Mounted (#2918): the bug is what the sent message renders, so the real
 * PortalConversation (shallow) and the real PortalMessageAttachments render.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { shallowMount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

vi.mock('axios', () => {
  const mk = () => ({
    get: vi.fn(() => Promise.resolve({ data: {} })), post: vi.fn(() => Promise.resolve({ data: {} })),
    put: vi.fn(), patch: vi.fn(), delete: vi.fn(),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
    defaults: { headers: { common: {} } },
  })
  return {
    default: Object.assign(
      { get: vi.fn(() => Promise.resolve({ data: {} })), post: vi.fn(), put: vi.fn(), delete: vi.fn(), create: mk },
      { interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
        defaults: { headers: { common: {} } } },
    ),
  }
})

import PortalConversation from '@/components/portal/PortalConversation.vue'
import PortalMessageAttachments from '@/components/portal/PortalMessageAttachments.vue'
import { useClientPortalStore } from '@/stores/clientPortal'
import { sentAttachments, attachmentsForRequest } from '@/components/portal/portalMessageAttachments'
import { partitionAttachments } from '@/components/portal/portalAttachments'
import { usePortalFileDrop, attachmentState, MAX_UPLOAD_BYTES } from '@/composables/usePortalFileDrop'

globalThis.ResizeObserver = globalThis.ResizeObserver || class { observe() {} unobserve() {} disconnect() {} }

const MAIN = { id: 'm', session_id: 'm', agent_name: 'scout', is_main: true, title: 'Main', last_message_at: '2026-09-20T10:00:00Z' }
const CHIP = '[data-testid="portal-attachment-chip"]'
const FAILED = '[data-testid="portal-message-attachment-failed"]'
const FILE = '[data-testid="portal-message-attachment-file"]'

let wrapper
let store
beforeEach(() => {
  document.body.innerHTML = ''
  setActivePinia(createPinia())
  store = useClientPortalStore()
  store.fetchHistory = vi.fn(async () => ({ sessionId: 'm', messages: [] }))
  store.streamPortalExecution = vi.fn(async () => {})
  store.startPortalChat = vi.fn(async () => ({ execution_id: 'e1', session_id: 'm' }))
  store.sendPortalChat = vi.fn(async () => ({ message_id: 'x' }))
  store.uploadDocument = vi.fn(async (agent, f) => ({ filename: f.name }))
  store.fetchUploadBlob = vi.fn(async () => new Blob(['x']))
})
afterEach(() => { wrapper?.unmount(); wrapper = null })

/** A real File whose reported size is over the client-side limit. */
function oversize(name, bytes = MAX_UPLOAD_BYTES + 1048576) {
  const f = new File(['x'], name, { type: 'application/pdf' })
  Object.defineProperty(f, 'size', { value: bytes })
  return f
}

async function mountConversation() {
  wrapper = shallowMount(PortalConversation, {
    props: { agent: { name: 'scout', playbooks: [] }, threads: [MAIN], sessionId: 'm' },
    global: { stubs: { PortalMessageAttachments: false, PortalAttachmentChip: false } },
    attachTo: document.body,
  })
  await flushPromises()
}

async function paste(files) {
  await wrapper.find('textarea').trigger('paste', { clipboardData: { files, types: ['Files'] } })
  await flushPromises()
}

async function send(text) {
  const ta = wrapper.find('textarea')
  await ta.setValue(text)
  await ta.trigger('keydown', { key: 'Enter' })
  await flushPromises()
}

describe('#3530 — a file refused before upload is not stored on the sent message', () => {
  it('keeps the refused file off the message and sends only the good file', async () => {
    const big = oversize('b1-oversize.pdf')
    const good = new File(['hello'], 'notes.txt', { type: 'text/plain' })
    await mountConversation()
    await paste([big, good])

    // Refused in the browser before any upload starts: no request for it.
    expect(store.uploadDocument).toHaveBeenCalledTimes(1)
    expect(store.uploadDocument.mock.calls[0][1]).toBe(good)
    // The person is told once, on the composer chip, with the reason.
    const chips = wrapper.findAll(CHIP)
    expect(chips).toHaveLength(2)
    const refusedChip = chips.find((c) => c.text().includes('b1-oversize.pdf'))
    expect(refusedChip.text()).toContain('Too large')

    await send('look at these')

    expect(store.startPortalChat).toHaveBeenCalledTimes(1)
    const opts = store.startPortalChat.mock.calls[0][3]
    expect(opts.attachments).toEqual([{ filename: 'notes.txt' }])

    const onMessage = wrapper.findComponent(PortalMessageAttachments).props('attachments')
    expect(onMessage.map((a) => a.filename)).toEqual(['notes.txt'])
    expect(wrapper.find(FAILED).exists()).toBe(false)
    expect(wrapper.find(FILE).text()).toContain('notes.txt')
  })

  it('still records an upload that was attempted and failed, with its reason', async () => {
    store.uploadDocument = vi.fn(async () => {
      throw Object.assign(new Error('413'), { response: { status: 413 } })
    })
    const f = new File(['x'], 'broken.bin', { type: 'application/octet-stream' })
    await mountConversation()
    await paste([f])
    expect(store.uploadDocument).toHaveBeenCalledTimes(1)

    await send('here it is')

    expect(store.startPortalChat).toHaveBeenCalledTimes(1)
    const opts = store.startPortalChat.mock.calls[0][3]
    expect(opts.attachments).toEqual([
      { filename: 'broken.bin', failed: true, error: 'The server rejected it as too large.' },
    ])
    const failed = wrapper.find(FAILED)
    expect(failed.exists()).toBe(true)
    expect(failed.text()).toContain('broken.bin')
    expect(failed.text()).toContain('The server rejected it as too large.')
  })
})

describe('#3530 — helper rules', () => {
  const file = new File(['x'], 'f')

  it('marks a pre-flight refusal and does not upload it', async () => {
    const upload = vi.fn(async () => ({}))
    const drop = usePortalFileDrop(upload)
    await drop.addFiles([oversize('big.pdf'), new File(['a'], 'ok.txt')])
    expect(upload).toHaveBeenCalledTimes(1)
    const [bad, ok] = drop.entries.value
    expect(bad.error).toMatch(/Too large/)
    expect(attachmentState(bad)).toBe('failed')
    expect(bad.refused).toBe(true)
    expect(ok.refused).toBe(false)
  })

  it('sentAttachments keeps attempted failures and skips pre-flight refusals', () => {
    const out = sentAttachments([
      { name: 'ok.txt', serverName: 'ok.txt', size: 2, file, error: '', refused: false },
      { name: 'in-flight.bin', size: 3, file, error: 'The server rejected it as too large.', refused: false },
      { name: 'big.pdf', size: 9, file, error: 'Too large (26.0 MB) — the limit is 25.0 MB.', refused: true },
    ])
    expect(out.map((a) => a.filename)).toEqual(['ok.txt', 'in-flight.bin'])
    expect(out[1]).toMatchObject({ failed: true, error: 'The server rejected it as too large.' })
    expect(attachmentsForRequest(out)).toEqual([
      { filename: 'ok.txt' },
      { filename: 'in-flight.bin', failed: true, error: 'The server rejected it as too large.' },
    ])
  })

  it('partitionAttachments ignores a pre-flight refusal on escalation', () => {
    const ok = { name: 'ok.txt', uploading: false, error: '', done: true, file }
    const refused = { name: 'big.pdf', uploading: false, error: 'Too large.', done: false, file, refused: true }
    const failed = { name: 'broken.bin', uploading: false, error: 'Server said no.', done: false, file }
    const { carried, dropped } = partitionAttachments([ok, refused, failed])
    expect(carried).toEqual([ok])
    expect(dropped).toEqual([failed])
  })
})
