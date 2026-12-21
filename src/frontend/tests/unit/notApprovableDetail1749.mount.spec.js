// @vitest-environment jsdom
/**
 * trinity-enterprise#1749 (validation must-fix) — the operator queue item
 * detail, like the card and `/m` (notApprovableSurfaces1749): the person the
 * platform withholds Approve from (`not_approvable`, per viewer) reads why and
 * is offered Reject only; anyone else reads the item unchanged. MOUNTED.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { reactive } from 'vue'

const store = reactive({ selectedItem: null, selectedItemId: null })

vi.mock('@/stores/operatorQueue', () => ({ useOperatorQueueStore: () => store }))
vi.mock('@/stores/agents', () => ({ useAgentsStore: () => ({ agents: [], agentRefForSlug: (name) => ({ name }) }) }))

import QueueItemDetail from '@/components/operator/QueueItemDetail.vue'

const NOTICE = 'You set the schedule that started this run, so you cannot approve it: “Send the note” cannot be undone. Someone else must approve it; you can still reject it.'
const item = (over = {}) => ({
  id: 'd1', agent_name: 'scout', type: 'approval', priority: 'medium', status: 'pending', raised_by: 'gate',
  title: 'Approve “Sign-off” in “Release note”?', question: 'Run 7 is waiting for this approval.',
  options: ['approve', 'reject'], decided_by_options: true, created_at: '2026-12-17T10:00:00Z',
  context: {}, proposal: { kind: 'workflow_approval', run_id: 'wfr_1', station: 'gate', run_no: 7 },
  not_approvable: null, ...over,
})

function mountWith(it) {
  store.selectedItem = it
  store.selectedItemId = it.id
  return mount(QueueItemDetail)
}
const options = (w) => w.findAll('button').map((b) => b.text().trim().toLowerCase())
  .filter((t) => t === 'approve' || t === 'reject')

describe('QueueItemDetail — an answer this person may not give', () => {
  beforeEach(() => { store.selectedItem = null })

  it('the starter reads why and is offered Reject only', () => {
    const w = mountWith(item({ not_approvable: { text: NOTICE, options: ['approve'] } }))
    expect(w.find('[data-testid="queue-detail-not-approvable"]').text()).toBe(NOTICE)
    expect(options(w)).toEqual(['reject'])
  })

  it('another approver reads no sentence, no raw rows, and both answers', () => {
    const w = mountWith(item())
    expect(w.find('[data-testid="queue-detail-not-approvable"]').exists()).toBe(false)
    expect(w.text()).not.toContain('cannot approve it')
    expect(w.text()).not.toContain('not_approvable')
    expect(options(w)).toEqual(['approve', 'reject'])
  })
})
