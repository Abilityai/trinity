// @vitest-environment jsdom
/**
 * ADDON-002 — Settings › Add-ons, mounted: state and health badges, the
 * capability list behind "Review and approve", approval sends the state write,
 * a refused write is shown on the row, and disabling is one click.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

vi.hoisted(() => {
  // uPlot (behind the canvas chart leaf) reads matchMedia at import time.
  globalThis.matchMedia = () => ({
    matches: false, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {},
  })
  const store = new Map()
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true,
    value: {
      getItem: (k) => (store.has(k) ? store.get(k) : null),
      setItem: (k, v) => store.set(k, String(v)),
      removeItem: (k) => store.delete(k),
      clear: () => store.clear(),
    },
  })
})
vi.mock('@/api', () => ({ default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() } }))

import api from '@/api'
import AddonsPanel from '@/components/settings/AddonsPanel.vue'

const GUARD = {
  id: 'guard', name: 'Guard', version: '0.3.0', description: 'Guardrails.', icon: 'shield',
  nav: { label: 'Guard' }, panels: [{ id: 'o', title: 'O', refresh_seconds: 0 }], has_settings: true, actions: [],
  manifest_version: 2, state: 'pending_approval', state_reason: 'an admin must approve this add-on',
  trinity_version: '>=1.0.0 <2.0.0',
  capabilities: ['events', 'policy_hooks', 'platform'], scopes: [],
  policy_hooks: [{ site: 'agent.start', timeout_ms: 1500, declared_failure_mode: 'fail_open', effective_failure_mode: 'fail_closed', security: true, wired: true }],
  events: { types: [{ type: 'audit.recorded', wired: true }], delivered: 3, failed: 0, dropped: 0, last_error: null },
  agent_tools: [], agent_panels: [], has_health: true,
  health: { status: 'degraded', message: 'egress observe', checks: [{ name: 'egress', status: 'degraded' }], compliance: { status: 'pass', summary: '12/12' } },
}

function mountPanel() {
  const pinia = createPinia()
  setActivePinia(pinia)
  return mount(AddonsPanel, {
    attachTo: document.body,
    global: { plugins: [pinia], stubs: { 'router-link': { template: '<a><slot /></a>' }, AddonSettingsForm: true } },
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  document.body.innerHTML = ''
})

describe('Settings › Add-ons (ADDON-002)', () => {
  it('shows state and health, and hides pages of an add-on that is not enabled', async () => {
    api.get.mockResolvedValue({ data: { addons: [GUARD], errors: [] } })
    const w = mountPanel()
    await flushPromises()
    expect(w.find('[data-testid="addon-state-guard"]').text()).toBe('Needs approval')
    expect(w.find('[data-testid="addon-health-guard"]').text()).toBe('Degraded')
    expect(w.text()).not.toContain('Open page')
    expect(w.find('[data-testid="addon-toggle-guard"]').text()).toBe('Review and approve')
  })

  it('details list the hooks with their failure mode and events', async () => {
    api.get.mockResolvedValue({ data: { addons: [GUARD], errors: [] } })
    const w = mountPanel()
    await flushPromises()
    await w.find('[data-testid="addon-details-toggle-guard"]').trigger('click')
    const d = w.find('[data-testid="addon-details-guard"]')
    expect(d.text()).toContain('starting an agent')
    expect(d.find('[data-testid="addon-hook-guard-agent.start"]').text()).toContain('refuse')
    expect(d.text()).toContain('Delivered 3')
    expect(d.text()).toContain('Compliance: pass')
  })

  it('approval lists what is granted, then sends the state write', async () => {
    api.get.mockResolvedValue({ data: { addons: [GUARD], errors: [] } })
    api.put.mockResolvedValue({ data: { ...GUARD, state: 'enabled', state_reason: null } })
    const w = mountPanel()
    await flushPromises()
    await w.find('[data-testid="addon-toggle-guard"]').trigger('click')
    await flushPromises()
    const modal = document.querySelector('[data-testid="addon-approve-modal"]')
    expect(modal.textContent).toContain('emergency stop')
    expect(api.put).not.toHaveBeenCalled()
    document.querySelector('[data-testid="addon-approve-confirm"]').click()
    await flushPromises()
    // A new approval observes every hook unless the admin chooses enforce.
    expect(api.put).toHaveBeenCalledWith('/api/addons/guard/state', { enabled: true, hook_modes: { 'agent.start': 'observe' } })
    expect(w.find('[data-testid="addon-state-guard"]').text()).toBe('Enabled')
    expect(w.text()).toContain('Open page')
  })

  it('the approval dialog offers enforce per hook, off by default', async () => {
    api.get.mockResolvedValue({ data: { addons: [GUARD], errors: [] } })
    api.put.mockResolvedValue({ data: { ...GUARD, state: 'enabled', state_reason: null } })
    const w = mountPanel()
    await flushPromises()
    await w.find('[data-testid="addon-toggle-guard"]').trigger('click')
    await flushPromises()
    const sw = document.querySelector('[data-testid="addon-approve-mode-agent.start"]')
    expect(sw.getAttribute('aria-checked')).toBe('false')
    sw.click()
    await flushPromises()
    document.querySelector('[data-testid="addon-approve-confirm"]').click()
    await flushPromises()
    expect(api.put).toHaveBeenCalledWith('/api/addons/guard/state', { enabled: true, hook_modes: { 'agent.start': 'enforce' } })
  })

  it('an enabled hook shows its mode and observed refusals; enforcing is an explicit, confirmed re-approval', async () => {
    const enabled = {
      ...GUARD,
      state: 'enabled',
      state_reason: null,
      policy_hooks: [{ ...GUARD.policy_hooks[0], mode: 'observe', failure_mode_override: 'fail_open',
        observed: { would_deny: 1, errors: 0, last_reason: 'image not in a profile', last_agent: 'a1', last_at: null } }],
    }
    api.get.mockResolvedValue({ data: { addons: [enabled], errors: [] } })
    api.put.mockResolvedValue({ data: { ...enabled, policy_hooks: [{ ...enabled.policy_hooks[0], mode: 'enforce' }] } })
    const w = mountPanel()
    await flushPromises()
    await w.find('[data-testid="addon-details-toggle-guard"]').trigger('click')
    const row = w.find('[data-testid="addon-hook-guard-agent.start"]')
    expect(row.text()).toContain('Observe')
    expect(w.find('[data-testid="addon-hook-observed-guard-agent.start"]').text()).toContain('Would have refused 1')
    await w.find('[data-testid="addon-hook-mode-guard-agent.start"]').trigger('click')
    await flushPromises()
    expect(api.put).not.toHaveBeenCalled()
    expect(document.querySelector('[data-testid="addon-mode-modal"]').textContent).toContain('refuse')
    document.querySelector('[data-testid="addon-mode-confirm"]').click()
    await flushPromises()
    expect(api.put).toHaveBeenCalledWith('/api/addons/guard/state', {
      enabled: true,
      hook_modes: { 'agent.start': 'enforce' },
      hook_failure_modes: { 'agent.start': 'fail_open' },
    })
    expect(w.find('[data-testid="addon-hook-guard-agent.start"]').text()).toContain('Enforce')
  })

  it('moving back to observe needs no confirmation', async () => {
    const enforced = { ...GUARD, state: 'enabled', state_reason: null, policy_hooks: [{ ...GUARD.policy_hooks[0], mode: 'enforce', failure_mode_override: null }] }
    api.get.mockResolvedValue({ data: { addons: [enforced], errors: [] } })
    api.put.mockResolvedValue({ data: { ...enforced, policy_hooks: [{ ...enforced.policy_hooks[0], mode: 'observe' }] } })
    const w = mountPanel()
    await flushPromises()
    await w.find('[data-testid="addon-details-toggle-guard"]').trigger('click')
    await w.find('[data-testid="addon-hook-mode-guard-agent.start"]').trigger('click')
    await flushPromises()
    expect(api.put).toHaveBeenCalledWith('/api/addons/guard/state', { enabled: true, hook_modes: { 'agent.start': 'observe' } })
  })

  it('a refused state write is shown on the row', async () => {
    api.get.mockResolvedValue({ data: { addons: [{ ...GUARD, state: 'enabled' }], errors: [] } })
    api.put.mockRejectedValue({ response: { data: { detail: 'the grant store cannot be read' } } })
    const w = mountPanel()
    await flushPromises()
    await w.find('[data-testid="addon-toggle-guard"]').trigger('click')
    await flushPromises()
    expect(api.put).toHaveBeenCalledWith('/api/addons/guard/state', { enabled: false })
    expect(w.text()).toContain('the grant store cannot be read')
  })

  it('an incompatible add-on offers no enable button', async () => {
    api.get.mockResolvedValue({ data: { addons: [{ ...GUARD, state: 'incompatible', state_reason: 'needs Trinity >=2.0.0; this is 1.0.5' }], errors: [] } })
    const w = mountPanel()
    await flushPromises()
    expect(w.find('[data-testid="addon-toggle-guard"]').exists()).toBe(false)
    expect(w.text()).toContain('needs Trinity >=2.0.0')
  })
})


describe('Agent page › Add-ons tab (ADDON-002 §c)', () => {
  it('fetches each enabled add-on agent panel with the agent name and skips disabled add-ons', async () => {
    const { default: AgentAddonPanels } = await import('@/components/addons/AgentAddonPanels.vue')
    const { useAddonsStore } = await import('@/stores/addons')
    const pinia = createPinia()
    setActivePinia(pinia)
    const store = useAddonsStore()
    store.addons = [
      { ...GUARD, state: 'enabled', agent_panels: [{ id: 'posture', title: 'Posture', refresh_seconds: 0 }] },
      { ...GUARD, id: 'off', name: 'Off', state: 'disabled', agent_panels: [{ id: 'x', title: 'X', refresh_seconds: 0 }] },
    ]
    store.hasLoaded = true
    api.get.mockResolvedValue({ data: { blocks: [], summary: 'image ok' } })
    const w = mount(AgentAddonPanels, { props: { agentName: 'alpha' }, global: { plugins: [pinia] } })
    await flushPromises()
    expect(api.get).toHaveBeenCalledTimes(1)
    expect(api.get).toHaveBeenCalledWith('/api/addons/guard/agent-panels/posture', { params: { agent: 'alpha' } })
    expect(w.text()).toContain('image ok')
    expect(w.text()).not.toContain('Off')
  })

  it('says so when no enabled add-on contributes an agent panel', async () => {
    const { default: AgentAddonPanels } = await import('@/components/addons/AgentAddonPanels.vue')
    const pinia = createPinia()
    setActivePinia(pinia)
    const w = mount(AgentAddonPanels, { props: { agentName: 'alpha' }, global: { plugins: [pinia] } })
    expect(w.text()).toContain('No enabled add-on contributes a panel')
  })
})
