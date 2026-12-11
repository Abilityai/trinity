// @vitest-environment jsdom
/**
 * The workflow screens hear a run change: the backend's thin
 * ``workflow_changed`` event (ids only) reaches the workflows store hook
 * through the app's real socket handler, on the operator rungs only.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'

const http = vi.hoisted(() => ({ get: vi.fn(async () => ({ data: [] })), post: vi.fn(async () => ({ data: { ticket: 't' } })) }))

vi.mock('axios', () => {
  const instance = {
    get: (...args) => http.get(...args),
    post: (...args) => http.post(...args),
    put: vi.fn(async () => ({ data: {} })),
    delete: vi.fn(async () => ({ data: {} })),
    defaults: { headers: { common: {} } },
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
  }
  return { default: { ...instance, create: vi.fn(() => instance) } }
})

import { useWebSocket } from '../../src/utils/websocket'
import { useAuthStore } from '../../src/stores/auth'
import { useWorkflowsStore } from '../../src/stores/workflows'

class FakeSocket {
  static last = null
  constructor(url) { this.url = url; FakeSocket.last = this }
  close() {}
  send() {}
}

async function hear(role, event) {
  const auth = useAuthStore()
  auth.isAuthenticated = true
  auth.token = 'jwt'
  auth.user = { email: 'x@example.com', role }
  const socket = useWebSocket()
  await socket.connect()
  FakeSocket.last.onmessage({ data: JSON.stringify(event) })
  socket.disconnect()
  return useWorkflowsStore()
}

describe('workflow_changed', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
    localStorage.setItem('token', 'jwt')
    globalThis.WebSocket = FakeSocket
  })

  it('reaches the workflows store hook with the ids', async () => {
    const store = await hear('operator', { event: 'workflow_changed', data: { workflow_id: 'wf_1', run_id: 'wfr_2' } })
    expect(store.changes).toBe(1)
    expect(store.lastChange).toEqual({ workflowId: 'wf_1', runId: 'wfr_2' })
  })

  it('a Workspace-only member’s stream does not feed it', async () => {
    const store = await hear('user', { event: 'workflow_changed', data: { workflow_id: 'wf_1', run_id: null } })
    expect(store.changes).toBe(0)
  })
})
