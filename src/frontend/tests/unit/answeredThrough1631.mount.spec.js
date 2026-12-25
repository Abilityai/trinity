// @vitest-environment jsdom
/**
 * abilityai/trinity-enterprise#1631 — an answer given from a chat channel names
 * the channel, in Operations and on the Workspace card; every other answer reads
 * as it did. The server sends a label (`answered_through`) or nothing.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { reactive } from 'vue'

const store = reactive({ selectedItem: null, selectedItemId: null, items: [] })

vi.mock('@/stores/operatorQueue', () => ({ useOperatorQueueStore: () => store }))
vi.mock('@/stores/agents', () => ({ useAgentsStore: () => ({ agents: [], agentRefForSlug: (name) => ({ name }) }) }))

import QueueItemDetail from '@/components/operator/QueueItemDetail.vue'
import ResolvedCard from '@/components/operator/ResolvedCard.vue'
import { queueEnding, queueEndingText, workspaceOwnAnswer } from '@/utils/operatorQueue'

const answered = (over = {}) => ({
  id: 'a1', agent_name: 'agent-a', type: 'approval', priority: 'high',
  title: 'Pay invoice', question: 'Release it?', options: ['Approve', 'Deny'],
  created_at: '2026-12-01T00:00:00Z', status: 'responded', disposition: 'answered',
  disposed_by: 'person', disposed_by_email: 'user@example.com', disposed_at: '2026-12-02T00:00:00Z',
  response: 'Approve', responded_by_email: 'user@example.com', responded_at: '2026-12-02T00:00:00Z', ...over,
})

function detail(item) {
  store.selectedItem = item
  store.selectedItemId = item.id
  return mount(QueueItemDetail).text().replace(/\s+/g, ' ')
}

// The card the Operations page renders in its Resolved list.
const resolvedMeta = (item) => mount(ResolvedCard, { props: { item }, global: { stubs: { AgentAvatar: true } } })
  .find('[data-testid="queue-ending-when"]').text()

describe('the door an answer came through', () => {
  beforeEach(() => { store.selectedItem = null })

  it('is on the Resolved card the Operations page shows', () => {
    expect(resolvedMeta(answered({ answered_through: 'Telegram' })))
      .toMatch(/^by user@example\.com via Telegram · \S/)
  })

  it('leaves the Resolved card as it was for every other answer', () => {
    expect(resolvedMeta(answered({ answered_through: null }))).toMatch(/^by user@example\.com · \S/)
  })

  it('is on the detail panel when the server names one', () => {
    expect(detail(answered({ answered_through: 'Telegram' }))).toContain('by user@example.com via Telegram ·')
  })

  it('is absent for every other answer', () => {
    const text = detail(answered({ answered_through: null }))
    expect(text).toContain('by user@example.com ·')
    expect(text).not.toContain('via')
  })

  it('is in the one ending sentence, on an answer only', () => {
    expect(queueEndingText(queueEnding(answered({ answered_through: 'Telegram' }))))
      .toBe('Answered by user@example.com via Telegram')
    expect(queueEndingText(queueEnding(answered()))).toBe('Answered by user@example.com')
    const cancelled = answered({ status: 'cancelled', disposition: 'cancelled', answered_through: 'Telegram' })
    expect(queueEndingText(queueEnding(cancelled))).not.toContain('Telegram')
  })

  it("is on the viewer's own Workspace answer", () => {
    const own = { kind: 'approval', ended_by: 'you', answer: 'Approve' }
    expect(workspaceOwnAnswer({ ...own, answered_through: 'Telegram' }))
      .toEqual({ past: 'approved', text: 'You approved via Telegram' })
    expect(workspaceOwnAnswer(own).text).toBe('You approved')
  })
})
