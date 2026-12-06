// @vitest-environment jsdom
/**
 * #4893: while monitoring is off a health reading keeps its status (it is not
 * expired after three cycles), so the Overview's verdict would read "Healthy"
 * for a days-old manual check with nothing saying when it was taken. The card
 * says how old the reading is, that monitoring is off, and who can turn it on.
 */
import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import OverviewHealth from '../../src/components/overview/OverviewHealth.vue'

const NOW = Date.parse('2026-12-05T12:00:00Z')
const THREE_DAYS_AGO = '2026-12-02T12:00:00Z'
const stubs = { 'router-link': { template: '<a data-testid="turn-on"><slot /></a>' } }
const t = (w, id) => w.find(`[data-testid="${id}"]`)

function card(health, extra = {}) {
  return mount(OverviewHealth, {
    props: {
      state: 'ready', historyLoaded: true, checks: [], sync: null, now: NOW,
      health: { aggregate_status: 'healthy', uptime_percent_24h: 100, avg_latency_24h_ms: 17, ...health },
      ...extra,
    },
    global: { stubs },
  })
}

describe('#4893 a reading kept while monitoring is off says how old it is', () => {
  it('shows the age and that monitoring is off next to the verdict, and offers the switch', () => {
    const admin = card({ monitoring_enabled: false, last_check_at: THREE_DAYS_AGO }, { isAdmin: true })
    expect(t(admin, 'overview-health-verdict').text()).toBe('Healthy')
    const age = t(admin, 'overview-health-age')
    expect(age.text()).toMatch(/^Last checked 3d ago\. Monitoring is off, so this reading is not refreshed\./)
    expect(t(admin, 'turn-on').text()).toBe('Turn monitoring on in Operations')

    const member = card({ monitoring_enabled: false, last_check_at: THREE_DAYS_AGO })
    expect(t(member, 'overview-health-age').text()).toMatch(/An admin can turn monitoring on in Operations\./)
    expect(t(member, 'turn-on').exists()).toBe(false)
  })

  it('says nothing extra while monitoring is on, or from an older backend', () => {
    expect(t(card({ monitoring_enabled: true, last_check_at: THREE_DAYS_AGO }), 'overview-health-age').exists()).toBe(false)
    expect(t(card({ last_check_at: THREE_DAYS_AGO }), 'overview-health-age').exists()).toBe(false)
  })

  it('does not name the switch twice when the card already says no checks were recorded', () => {
    const wrapper = card(
      { monitoring_enabled: false, last_check_at: THREE_DAYS_AGO, uptime_percent_24h: null, avg_latency_24h_ms: null },
      { isAdmin: true },
    )
    expect(t(wrapper, 'overview-health-age').text()).toMatch(/^Last checked 3d ago\./)
    expect(t(wrapper, 'overview-health-off').exists()).toBe(true)
    expect(wrapper.findAll('[data-testid="turn-on"]')).toHaveLength(1)
  })
})
