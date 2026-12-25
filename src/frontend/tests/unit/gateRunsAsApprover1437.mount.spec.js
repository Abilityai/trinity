// @vitest-environment jsdom
/**
 * trinity-enterprise#1437 (G1) — when THIS viewer's Approve runs a gated request
 * with owner-level access (`gate.runs_as_approver`, the platform's per-viewer
 * answer), the card shows the whole input — never folded, never scrolled out of
 * view — and says the run has owner-level access. Every other viewer's card is
 * unchanged. MOUNTED (#2918).
 */
import { describe, it, expect, vi } from 'vitest'
import { mount, RouterLinkStub } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

vi.mock('@/stores/auth', () => ({
  useAuthStore: () => ({ isAuthenticated: true, authHeader: {}, logout: vi.fn(), user: { role: 'operator' } }),
}))

import GatedSkillRequest from '@/components/operator/GatedSkillRequest.vue'

const LONG = Array.from({ length: 30 }, (_, i) => `line ${i} of the request`).join('\n')

const item = (gateOver = {}) => ({
  id: 'g1', agent_name: 'finance', request_id: 'gate-abc', type: 'approval', status: 'pending',
  options: ['Approve', 'Reject'], created_at: '2026-11-30T08:00:00Z', expires_at: null,
  proposal: { kind: 'gated_skill', input: LONG },
  gate: {
    skills: [{ name: 'pay-invoice', description: 'Pays one invoice.' }],
    requester: { kind: 'person', label: 'sam@example.com' }, state: 'pending',
    waiting_on: [], can_decide: true, request: null, ...gateOver,
  },
})

function mountCard(over) {
  setActivePinia(createPinia())
  return mount(GatedSkillRequest, { props: { item: item(over) }, global: { stubs: { RouterLink: RouterLinkStub } } })
}

describe('the gate card for a viewer whose Approve runs it with owner-level access', () => {
  it('shows the whole input, with no fold and no scroll box, and says so', () => {
    const w = mountCard({ runs_as_approver: true })
    const box = w.find('[data-testid="gate-card-input"]')
    expect(box.classes()).not.toContain('max-h-24')
    expect(box.classes()).not.toContain('max-h-80')
    expect(w.find('[data-testid="gate-card-input-toggle"]').exists()).toBe(false)
    expect(w.findAll('[data-testid="gate-card-input-line"]')).toHaveLength(30)
    expect(w.find('[data-testid="gate-card-hint"]').text()).toContain('with owner-level access')
    expect(w.find('[data-testid="gate-card-hint"]').text()).toContain('its reply goes back to sam@example.com')
  })

  it('keeps every other viewer’s card as it was: folded, boxed, the plain hint', () => {
    const w = mountCard({ runs_as_approver: false })
    expect(w.find('[data-testid="gate-card-input"]').classes()).toContain('max-h-24')
    expect(w.find('[data-testid="gate-card-input-toggle"]').exists()).toBe(true)
    expect(w.find('[data-testid="gate-card-hint"]').text()).not.toContain('owner-level')
  })
})
