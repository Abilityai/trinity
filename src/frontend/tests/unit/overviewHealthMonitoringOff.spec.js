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
      state: 'ready', historyLoaded: true, buckets: null, sync: null, now: NOW,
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

// The windowed figures come from whatever checks happen to fall in the last
// 24h; with monitoring off that is often one manual check, and "100%
// reachable" alone reads like a day of watching.
// The health read carries both counts, taken over the rows its figures are from.
// The value and its label are sibling spans; read them as one line.
const line = (w, id) => [...t(w, id).element.parentElement.children].map((e) => e.textContent.trim()).join(' ')
const off = { monitoring_enabled: false, last_check_at: THREE_DAYS_AGO }

describe('#4893 with monitoring off the windowed figures say how many checks they come from', () => {
  it('one check', () => {
    const w = card({ ...off, avg_latency_24h_ms: 18, checks_24h: 1, latency_samples_24h: 1 })
    expect(line(w, 'overview-health-uptime')).toBe('100% reachable · 1 check in the last 24h')
    expect(line(w, 'overview-health-latency')).toBe('18 ms avg latency over those checks')
  })

  it('says checks in the plural, and how many of them timed a reply', () => {
    const w = card({ ...off, uptime_percent_24h: 66.7, avg_latency_24h_ms: 20, checks_24h: 3, latency_samples_24h: 2 })
    expect(line(w, 'overview-health-uptime')).toBe('66.7% reachable · 3 checks in the last 24h')
    expect(line(w, 'overview-health-latency')).toBe('20 ms avg latency over 2 of those checks')
  })

  it('keeps the wording unchanged while monitoring is on', () => {
    const w = card({ ...off, monitoring_enabled: true, avg_latency_24h_ms: 18, checks_24h: 1, latency_samples_24h: 1 })
    expect(line(w, 'overview-health-uptime')).toBe('100% reachable, last 24h')
    expect(line(w, 'overview-health-latency')).toBe('18 ms avg latency, 24h')
  })

  it('counts from the health read, not from the clock hours of the week', () => {
    // 12:40 now, so 24 hours ago is 12:40 yesterday. The week holds a check at
    // 12:10 (outside) and one at 12:50 (inside) in one 12:00 bucket, so neither
    // its last 25 buckets (3) nor its last 24 (1) give the 2 inside the window.
    const now = NOW + 40 * 60000
    const hour = (iso, checks) => ({ bucket_start: iso, checks, reachable: checks, latency_samples: checks, avg_latency_ms: 18 })
    const buckets = {
      window_start: '2026-11-28T12:40:00Z', window_end: new Date(now).toISOString(), bucket_seconds: 3600, checks: 3,
      buckets: [hour('2026-12-04T12:00:00Z', 2), hour('2026-12-05T09:00:00Z', 1)],
    }
    const w = card({ ...off, avg_latency_24h_ms: 18, checks_24h: 2, latency_samples_24h: 1 }, { buckets, now })
    expect(line(w, 'overview-health-uptime')).toBe('100% reachable · 2 checks in the last 24h')
    expect(line(w, 'overview-health-latency')).toBe('18 ms avg latency over 1 of those checks')
  })

  it.each([
    ['absent (an older backend)', {}],
    ['null', { checks_24h: null, latency_samples_24h: null }],
  ])('keeps the usual wording when the counts are %s', (_, counts) => {
    const w = card({ ...off, avg_latency_24h_ms: 18, ...counts })
    expect(line(w, 'overview-health-uptime')).toBe('100% reachable, last 24h')
    expect(line(w, 'overview-health-latency')).toBe('18 ms avg latency, 24h')
  })

  it('keeps "—" when no check falls in the window', () => {
    const w = card({ ...off, uptime_percent_24h: null, avg_latency_24h_ms: null, checks_24h: 0, latency_samples_24h: 0 })
    expect(line(w, 'overview-health-uptime')).toBe('— reachable, last 24h')
    expect(line(w, 'overview-health-latency')).toBe('— avg latency, 24h')
  })
})
