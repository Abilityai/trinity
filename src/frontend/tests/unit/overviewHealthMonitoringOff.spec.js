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
      state: 'ready', historyLoaded: true, buckets: null, dayBuckets: null, sync: null, now: NOW,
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
const HOUR = 60 * 60 * 1000
const check = (hoursAgo, latency_ms = 18, reachable = true) => ({ at: NOW - hoursAgo * HOUR, reachable, latency_ms })
// `GET /history/buckets?hours=…` as the route answers it: only checks inside
// [now - hours, now], grouped by whole clock hour, the first and last partial.
function bucketsOf(checks, hours, now = NOW) {
  const start = now - hours * HOUR
  const inWindow = checks.filter((c) => c.at >= start && c.at <= now)
  const buckets = []
  for (let from = Math.floor(start / HOUR) * HOUR; from <= now; from += HOUR) {
    const rows = inWindow.filter((c) => c.at >= from && c.at < from + HOUR)
    const timed = rows.filter((c) => c.latency_ms != null)
    buckets.push({
      bucket_start: new Date(from).toISOString(),
      checks: rows.length,
      reachable: rows.filter((c) => c.reachable).length,
      latency_samples: timed.length,
      avg_latency_ms: timed.length ? timed.reduce((n, c) => n + c.latency_ms, 0) / timed.length : null,
    })
  }
  return {
    agent_name: 'scout', check_type: 'network', hours, bucket_seconds: 3600,
    window_start: new Date(start).toISOString(), window_end: new Date(now).toISOString(),
    checks: inWindow.length, buckets,
  }
}
const reads = (checks, now = NOW) => ({ buckets: bucketsOf(checks, 168, now), dayBuckets: bucketsOf(checks, 24, now), now })
// The value and its label are sibling spans; read them as one line.
const line = (w, id) => [...t(w, id).element.parentElement.children].map((e) => e.textContent.trim()).join(' ')

describe('#4893 with monitoring off the windowed figures say how many checks they come from', () => {
  it('one check in the window (an older one outside it does not count)', () => {
    const w = card(
      { monitoring_enabled: false, last_check_at: THREE_DAYS_AGO, avg_latency_24h_ms: 18 },
      reads([check(2), check(72)]),
    )
    expect(line(w, 'overview-health-uptime')).toBe('100% reachable · 1 check in the last 24h')
    expect(line(w, 'overview-health-latency')).toBe('18 ms avg latency over those checks')
  })

  it('says checks in the plural, and how many of them timed a reply', () => {
    const w = card(
      { monitoring_enabled: false, last_check_at: THREE_DAYS_AGO, uptime_percent_24h: 66.7, avg_latency_24h_ms: 20 },
      reads([check(1, 18), check(5, 22), check(9, null, false)]),
    )
    expect(line(w, 'overview-health-uptime')).toBe('66.7% reachable · 3 checks in the last 24h')
    expect(line(w, 'overview-health-latency')).toBe('20 ms avg latency over 2 of those checks')
  })

  it('keeps the wording unchanged while monitoring is on', () => {
    const w = card({ monitoring_enabled: true, last_check_at: THREE_DAYS_AGO, avg_latency_24h_ms: 18 }, reads([check(2)]))
    expect(line(w, 'overview-health-uptime')).toBe('100% reachable, last 24h')
    expect(line(w, 'overview-health-latency')).toBe('18 ms avg latency, 24h')
  })

  it('cuts at 24 hours, not at the clock hour that 24 hours ago falls in', () => {
    // 12:40 now, so the cut is 12:40 yesterday: 12:50 counts and 12:10 does not,
    // though the week's payload holds both in one 12:00 bucket.
    const now = NOW + 40 * 60000
    const at = (iso, latency_ms) => ({ at: Date.parse(iso), reachable: true, latency_ms })
    const checks = [at('2026-12-04T12:10:00Z', 30), at('2026-12-04T12:50:00Z', null), at('2026-12-05T09:00:00Z', 18)]
    const props = reads(checks, now)
    expect(props.buckets.buckets.find((b) => b.bucket_start === '2026-12-04T12:00:00.000Z').checks).toBe(2)
    const w = card({ monitoring_enabled: false, last_check_at: '2026-12-05T09:00:00Z', avg_latency_24h_ms: 18 }, props)
    expect(line(w, 'overview-health-uptime')).toBe('100% reachable · 2 checks in the last 24h')
    expect(line(w, 'overview-health-latency')).toBe('18 ms avg latency over 1 of those checks')
  })

  it('keeps the usual wording when the count could not be read', () => {
    const props = { ...reads([check(2)]), dayBuckets: null }
    const w = card({ monitoring_enabled: false, last_check_at: THREE_DAYS_AGO, avg_latency_24h_ms: 18 }, props)
    expect(line(w, 'overview-health-uptime')).toBe('100% reachable, last 24h')
    expect(line(w, 'overview-health-latency')).toBe('18 ms avg latency, 24h')
  })

  it('keeps "—" when no check falls in the window', () => {
    const w = card(
      { monitoring_enabled: false, last_check_at: THREE_DAYS_AGO, uptime_percent_24h: null, avg_latency_24h_ms: null },
      reads([check(72)]),
    )
    expect(line(w, 'overview-health-uptime')).toBe('— reachable, last 24h')
    expect(line(w, 'overview-health-latency')).toBe('— avg latency, 24h')
  })

  it('a check under a second old reads "just now", not "now ago"', () => {
    const w = card({ monitoring_enabled: false, last_check_at: new Date(NOW - 300).toISOString() })
    expect(t(w, 'overview-health-age').text()).toMatch(/^Last checked just now\. Monitoring is off/)
  })
})
