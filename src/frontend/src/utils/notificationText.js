import { t, te } from '@/i18n'

const TITLE_PATTERNS = [
  [/^Agent (.+) heartbeat lost$/, 'notifications.titles.heartbeatLost', (m) => ({ agent: m[1] })],
  [/^Agent (.+) heartbeat recovered$/, 'notifications.titles.heartbeatRecovered', (m) => ({ agent: m[1] })],
  [/^Agent (.+) restarting frequently$/, 'notifications.titles.restarting', (m) => ({ agent: m[1] })],
  [/^Agent (.+) has critical ([A-Za-z0-9_]+) usage$/, 'notifications.titles.criticalUsage', (m) => ({ agent: m[1], resource: m[2] })],
  [/^Agent (.+) event dispatches capped$/, 'notifications.titles.dispatchesCapped', (m) => ({ agent: m[1] })],
  [/^Agent (.+) wakes capped$/, 'notifications.titles.wakesCapped', (m) => ({ agent: m[1] })],
  [/^Agent (.+) killed by OOM$/, 'notifications.titles.oom', (m) => ({ agent: m[1] })],
  [/^Agent (.+) crashed$/, 'notifications.titles.crashed', (m) => ({ agent: m[1] })],
  [/^Agent (.+) stopped$/, 'notifications.titles.stopped', (m) => ({ agent: m[1] })],
  [/^Agent (.+) recovered$/, 'notifications.titles.recovered', (m) => ({ agent: m[1] })],
  [/^Agent (.+) is ([a-z_]+)$/, 'notifications.titles.status', (m) => ({ agent: m[1], status: m[2] })],
]

/** Known monitoring titles stay in the database in English and are shown in the active locale. */
export function notificationTitle(title) {
  if (!title) return ''
  for (const [re, key, params] of TITLE_PATTERNS) {
    const match = String(title).match(re)
    if (match) return t(key, params(match))
  }
  return title
}

export function notificationLabel(group, value) {
  if (!value) return ''
  const key = `notifications.${group}.${value}`
  return te(key) ? t(key) : value
}
