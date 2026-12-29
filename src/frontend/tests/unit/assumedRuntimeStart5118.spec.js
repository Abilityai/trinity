/**
 * #5118: a start that had to assume the runtime is a warning, not a success.
 *
 * Drives the real composables: the lifecycle one decides the type from the
 * start answer, and the notification one keeps a warning on screen until it is
 * dismissed, since it says what to do.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'
import { useAgentLifecycle } from '../../src/composables/useAgentLifecycle'
import { useNotification } from '../../src/composables/useNotification'

function start(answer) {
  const agent = ref({ name: 'a1', status: 'stopped' })
  const shown = vi.fn()
  const store = { startAgent: vi.fn().mockResolvedValue(answer) }
  const { startAgent } = useAgentLifecycle(agent, store, null, shown)
  return startAgent().then(() => ({ agent, shown }))
}

describe('a start on an assumed runtime', () => {
  beforeEach(() => vi.useFakeTimers())
  afterEach(() => vi.useRealTimers())

  it('is shown as a warning and marks the agent', async () => {
    const { agent, shown } = await start({ message: 'Agent a1 started. Not on record.', runtime_assumed: true })
    expect(shown).toHaveBeenCalledWith('Agent a1 started. Not on record.', 'warning')
    expect(agent.value.runtime_assumed).toBe(true)
    expect(agent.value.status).toBe('running')
  })

  it('a start that knew the runtime stays a success', async () => {
    const { agent, shown } = await start({ message: 'Agent a1 started', runtime_assumed: false })
    expect(shown).toHaveBeenCalledWith('Agent a1 started', 'success')
    expect(agent.value.runtime_assumed).toBeUndefined()
  })

  it('a warning stays until dismissed; a success goes away', () => {
    const { notification, showNotification, dismissNotification } = useNotification()
    showNotification('assumed', 'warning')
    vi.advanceTimersByTime(60000)
    expect(notification.value).toEqual({ message: 'assumed', type: 'warning' })
    dismissNotification()
    expect(notification.value).toBeNull()
    showNotification('started', 'success')
    vi.advanceTimersByTime(3000)
    expect(notification.value).toBeNull()
  })
})
